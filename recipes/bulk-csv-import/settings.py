"""Bounded configuration for private CSV import services."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    upload_dir: Path
    state_db: Path
    target_origin: str
    target_token: str = field(repr=False)
    mapping_version: str
    max_file_bytes: int
    max_rows: int
    max_field_chars: int
    batch_size: int
    concurrency: int
    max_attempts: int
    request_timeout: int
    job_timeout: int
    lease_seconds: int
    idempotency_window: int


def load_settings() -> Settings:
    def required(key):
        value = os.environ.get("CSV_" + key, "")
        if not value or value.strip() != value or any(ord(c) < 32 for c in value):
            raise ValueError(f"CSV_{key} must be set without surrounding whitespace or controls")
        return value

    def number(key, maximum):
        value = required(key)
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= maximum:
            raise ValueError(f"CSV_{key} must be between 1 and {maximum}")
        return int(value)

    def absolute_path(key):
        value = Path(required(key))
        if not value.is_absolute() or ".." in value.parts:
            raise ValueError(f"CSV_{key} must be an absolute path without parent traversal")
        return value

    allow_http = os.environ.get("CSV_ALLOW_LOCAL_HTTP", "false")
    if allow_http not in {"true", "false"}:
        raise ValueError("CSV_ALLOW_LOCAL_HTTP must be true or false")
    target = required("TARGET_ORIGIN")
    try:
        parsed = urlsplit(target)
        port = parsed.port
    except ValueError:
        raise ValueError("CSV_TARGET_ORIGIN is invalid") from None
    if (
        not parsed.hostname
        or parsed.scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or port == 0
        or "\\" in target
        or any(c.isspace() for c in target)
    ):
        raise ValueError("CSV_TARGET_ORIGIN must be an origin without credentials, path, query or fragment")
    if parsed.scheme == "http" and not (
        allow_http == "true" and parsed.hostname in {"crm", "localhost", "127.0.0.1"}
    ):
        raise ValueError("CSV_TARGET_ORIGIN requires HTTPS outside the explicit local mock allowlist")
    mapping = required("MAPPING_VERSION")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", mapping):
        raise ValueError("CSV_MAPPING_VERSION must be a short stable identifier")
    settings = Settings(
        upload_dir=absolute_path("UPLOAD_DIR"),
        state_db=absolute_path("STATE_DB"),
        target_origin=target,
        target_token=required("TARGET_TOKEN"),
        mapping_version=mapping,
        max_file_bytes=number("MAX_FILE_BYTES", 104857600),
        max_rows=number("MAX_ROWS", 100000),
        max_field_chars=number("MAX_FIELD_CHARS", 65536),
        batch_size=number("BATCH_SIZE", 1000),
        concurrency=number("CONCURRENCY", 16),
        max_attempts=number("MAX_ATTEMPTS", 10),
        request_timeout=number("REQUEST_TIMEOUT_SECONDS", 60),
        job_timeout=number("JOB_TIMEOUT_SECONDS", 86400),
        lease_seconds=number("LEASE_SECONDS", 300),
        idempotency_window=number("IDEMPOTENCY_WINDOW_SECONDS", 604800),
    )
    if settings.concurrency > settings.batch_size or settings.batch_size > settings.max_rows:
        raise ValueError("Concurrency must fit within a batch and a batch within the row limit")
    if not settings.request_timeout < settings.lease_seconds < settings.job_timeout:
        raise ValueError("Request timeout must be shorter than the lease and the job deadline")
    if settings.job_timeout >= settings.idempotency_window:
        raise ValueError("Job deadline must be shorter than the target idempotency window")
    if settings.state_db == settings.upload_dir or settings.state_db.is_relative_to(settings.upload_dir):
        raise ValueError("State database must be separate from registered uploads")
    return settings
