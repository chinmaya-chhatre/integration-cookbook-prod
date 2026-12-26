"""Validated settings for the local tracing demonstration."""

import os
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    state_db: str
    target_origin: str
    target_token: str = field(repr=False)
    max_body_bytes: int = 65536
    request_timeout: int = 5
    trigger_secret: str = field(default="", repr=False)


def load_settings() -> Settings:
    state = os.environ.get("TRACE_STATE_DB", "/data/trace.sqlite3")
    path = PurePosixPath(state)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or state.endswith("/")
        or path.name in {"", "."}
        or any(ord(c) < 32 for c in state)
    ):
        raise ValueError("TRACE_STATE_DB must be an absolute file path")
    origin = os.environ.get("TRACE_TARGET_ORIGIN", "https://target.example.test")
    parsed = urlsplit(origin)
    local = parsed.hostname in {"target", "localhost", "127.0.0.1"}
    allow_http = os.environ.get("TRACE_ALLOW_LOCAL_HTTP", "false")
    if allow_http not in {"true", "false"}:
        raise ValueError("TRACE_ALLOW_LOCAL_HTTP must be true or false")
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(c.isspace() or ord(c) < 32 for c in origin)
        or (parsed.scheme == "http" and not (local and allow_http == "true"))
    ):
        raise ValueError("TRACE_TARGET_ORIGIN must be an approved HTTPS origin")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("TRACE_TARGET_ORIGIN port is invalid")
    token = os.environ.get("TRACE_TARGET_TOKEN", "")
    if not token or token != token.strip() or any(ord(c) < 32 or ord(c) == 127 for c in token):
        raise ValueError("TRACE_TARGET_TOKEN must be a nonempty token")
    limit = int(os.environ.get("TRACE_MAX_BODY_BYTES", "65536"))
    timeout = int(os.environ.get("TRACE_REQUEST_TIMEOUT_SECONDS", "5"))
    if not 1 <= limit <= 1048576 or not 1 <= timeout <= 30:
        raise ValueError("Tracing request limits are outside their supported bounds")
    trigger_secret = os.environ.get("TRACE_TRIGGER_SECRET", "")
    if not trigger_secret or trigger_secret != trigger_secret.strip():
        raise ValueError("TRACE_TRIGGER_SECRET must be nonempty without surrounding whitespace")
    return Settings(state, origin, token, limit, timeout, trigger_secret)
