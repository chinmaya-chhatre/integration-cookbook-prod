"""OAuth client with fixed destinations and bounded request retries."""

from __future__ import annotations

import base64
import http.client
import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode, urlsplit

from settings import Settings


class SyncError(Exception):
    """A safe outcome code suitable for a stored job result."""

    def __init__(self, code: str, uncertain: bool = False):
        super().__init__(code)
        self.uncertain = uncertain


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str] = field(repr=False)
    body: bytes = field(repr=False)


def send(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float, maximum: int
) -> Response:
    """Send to the fixed origin with TLS verification and no redirect handling."""
    parsed = urlsplit(url)
    connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=timeout)
    deadline = time.monotonic() + timeout
    try:
        connection.connect()
        sock = connection.sock
        sock.settimeout(max(0.001, deadline - time.monotonic()))
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        connection.request(method, path, body=body, headers=headers)
        sock.settimeout(max(0.001, deadline - time.monotonic()))
        response = connection.getresponse()
        chunks = []
        size = 0
        while not response.isclosed():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock.settimeout(remaining)
            chunk = response.read1(min(8192, maximum + 1 - size))
            size += len(chunk)
            if size > maximum:
                raise SyncError("response_too_large", method == "POST")
            if not chunk:
                break
            chunks.append(chunk)
        return Response(response.status, {k.lower(): v for k, v in response.getheaders()}, b"".join(chunks))
    finally:
        connection.close()


def decode(response: Response) -> dict:
    try:
        value = json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        raise SyncError("invalid_json") from None
    if not isinstance(value, dict):
        raise SyncError("invalid_object")
    return value


def retry_delay(value: str | None, now: float, fallback: float) -> float:
    if value is not None:
        value = value.strip()
        if value.isascii() and value.isdecimal():
            # Large server delays cannot be represented as a useful local wait.
            return float(value) if len(value) < 10 else math.inf
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            return max(0.0, date.timestamp() - now)
        except (ValueError, TypeError, OverflowError):
            pass
    return fallback


class Client:
    def __init__(
        self,
        settings: Settings,
        transport: Callable = send,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ):
        self.settings = settings
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.jitter = jitter
        self.tokens: dict[str, tuple[str, float]] = {}

    def remaining(self, deadline: float) -> float:
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise SyncError("deadline_exhausted")
        return remaining

    def wait(self, response: Response | None, attempt: int, deadline: float) -> None:
        fallback = min(16, 2**attempt) + self.jitter()
        delay = retry_delay(response.headers.get("retry-after") if response else None, self.clock(), fallback)
        if delay >= self.remaining(deadline):
            raise SyncError(
                "rate_limited" if response and response.status == 429 else "retry_budget_exhausted"
            )
        self.sleep(delay)

    def exchange(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, deadline: float
    ) -> Response:
        timeout = min(self.settings.request_timeout, self.remaining(deadline))
        response = self.transport(method, url, headers, body, timeout, self.settings.max_response_bytes)
        self.remaining(deadline)
        if len(response.body) > self.settings.max_response_bytes:
            raise SyncError("response_too_large", method == "POST")
        return response

    def token(self, service: str, deadline: float) -> str:
        cached = self.tokens.get(service)
        if cached and self.clock() < cached[1]:
            return cached[0]
        source = service == "source"
        cfg = self.settings
        origin = cfg.source_origin if source else cfg.target_origin
        identity = cfg.source_client_id if source else cfg.target_client_id
        secret = cfg.source_client_secret if source else cfg.target_client_secret
        scope = cfg.source_scope if source else cfg.target_scope
        credentials = f"{quote(identity, safe='')}:{quote(secret, safe='')}".encode()
        headers = {
            "Authorization": "Basic " + base64.b64encode(credentials).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        body = urlencode({"grant_type": "client_credentials", "scope": scope}).encode()
        for attempt in range(cfg.max_attempts):
            response = None
            try:
                response = self.exchange("POST", origin + "/oauth/token", headers, body, deadline)
            except (OSError, http.client.HTTPException):
                pass
            if response and response.status == 200:
                value = decode(response)
                token, lifetime = value.get("access_token"), value.get("expires_in")
                if (
                    not isinstance(token, str)
                    or not token
                    or len(token) > 4096
                    or not token.isascii()
                    or any(ord(c) <= 32 or ord(c) == 127 for c in token)
                    or str(value.get("token_type", "")).lower() != "bearer"
                    or isinstance(lifetime, bool)
                    or not isinstance(lifetime, (int, float))
                    or not math.isfinite(lifetime)
                    or lifetime <= 0
                    or value.get("scope", scope) != scope
                ):
                    raise SyncError("invalid_token_response")
                self.tokens[service] = (token, self.clock() + max(0, lifetime - cfg.token_margin))
                return token
            if response and response.status not in {429, 500, 502, 503, 504}:
                raise SyncError("token_rejected")
            if attempt + 1 == cfg.max_attempts:
                raise SyncError("token_attempts_exhausted")
            self.wait(response, attempt, deadline)
        raise SyncError("token_attempts_exhausted")

    def api(
        self,
        service: str,
        path: str,
        deadline: float,
        body: bytes | None = None,
        key: str | None = None,
        before_send: Callable[[], None] = lambda: None,
    ) -> dict:
        method = "POST" if body is not None else "GET"
        origin = self.settings.source_origin if service == "source" else self.settings.target_origin
        refreshed = False
        ambiguous = False
        for attempt in range(self.settings.max_attempts):
            try:
                token = self.token(service, deadline)
                headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
                if key:
                    headers.update({"Idempotency-Key": key, "Content-Type": "application/json"})
                before_send()
                response = None
                try:
                    response = self.exchange(method, origin + path, headers, body, deadline)
                except (OSError, http.client.HTTPException):
                    ambiguous = body is not None
                if response and 200 <= response.status < 300:
                    try:
                        return decode(response)
                    except SyncError:
                        raise SyncError("invalid_api_response", body is not None) from None
                if response and response.status == 401 and not refreshed:
                    self.tokens.pop(service, None)
                    refreshed = True
                    continue
                if response and response.status not in {429, 500, 502, 503, 504}:
                    raise SyncError(
                        "api_rejected", ambiguous or (body is not None and response.status == 409)
                    )
                if response and response.status >= 500 and body is not None:
                    ambiguous = True
                if attempt + 1 == self.settings.max_attempts:
                    raise SyncError("api_attempts_exhausted", ambiguous)
                self.wait(response, attempt, deadline)
            except SyncError as error:
                raise SyncError(str(error), error.uncertain or ambiguous) from None
        raise SyncError("api_attempts_exhausted", ambiguous)
