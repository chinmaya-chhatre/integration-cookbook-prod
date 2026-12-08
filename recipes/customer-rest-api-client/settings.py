"""Validated settings shared by the local stack and the future sync executor."""

import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    source_origin: str
    target_origin: str
    source_client_id: str
    source_client_secret: str = field(repr=False)
    source_scope: str
    target_client_id: str
    target_client_secret: str = field(repr=False)
    target_scope: str
    state_db: str
    page_size: int
    max_pages: int
    max_response_bytes: int
    max_attempts: int
    job_timeout: int
    request_timeout: int
    token_margin: int
    idempotency_window: int


def load_settings() -> Settings:
    def required(key):
        value = os.environ.get("REST_" + key, "")
        if not value or value.strip() != value:
            raise ValueError(f"REST_{key} must be set without surrounding whitespace")
        return value

    def number(key, maximum):
        value = required(key)
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= maximum:
            raise ValueError(f"REST_{key} must be between 1 and {maximum}")
        return int(value)

    allow_http = os.environ.get("REST_ALLOW_LOCAL_HTTP", "false")
    if allow_http not in {"true", "false"}:
        raise ValueError("REST_ALLOW_LOCAL_HTTP must be true or false")

    def origin(key, local_host):
        value = required(key)
        parsed = urlsplit(value)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError(f"REST_{key} has an invalid port") from None
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or port == 0
            or any(c.isspace() for c in value)
            or "\\" in value
            or parsed.scheme not in {"http", "https"}
        ):
            raise ValueError(f"REST_{key} must be an origin without credentials, path, query or fragment")
        if parsed.scheme == "http" and not (
            allow_http == "true" and parsed.hostname in {local_host, "localhost", "127.0.0.1"}
        ):
            raise ValueError(f"REST_{key} requires HTTPS outside the explicit local mock allowlist")
        return value

    settings = Settings(
        source_origin=origin("SOURCE_ORIGIN", "source"),
        target_origin=origin("TARGET_ORIGIN", "crm"),
        source_client_id=required("SOURCE_CLIENT_ID"),
        source_client_secret=required("SOURCE_CLIENT_SECRET"),
        source_scope=required("SOURCE_SCOPE"),
        target_client_id=required("TARGET_CLIENT_ID"),
        target_client_secret=required("TARGET_CLIENT_SECRET"),
        target_scope=required("TARGET_SCOPE"),
        state_db=required("STATE_DB"),
        page_size=number("PAGE_SIZE", 100),
        max_pages=number("MAX_PAGES", 10000),
        max_response_bytes=number("MAX_RESPONSE_BYTES", 10485760),
        max_attempts=number("MAX_ATTEMPTS", 10),
        job_timeout=number("JOB_TIMEOUT_SECONDS", 3600),
        request_timeout=number("REQUEST_TIMEOUT_SECONDS", 60),
        token_margin=number("TOKEN_MARGIN_SECONDS", 60),
        idempotency_window=number("IDEMPOTENCY_WINDOW_SECONDS", 604800),
    )
    if settings.request_timeout >= settings.job_timeout:
        raise ValueError("Request timeout must be shorter than the job deadline")
    if settings.job_timeout >= settings.idempotency_window:
        raise ValueError("Job deadline must be shorter than the target idempotency window")
    if settings.source_client_id == settings.target_client_id:
        raise ValueError("Use separate source and target client identities")
    return settings
