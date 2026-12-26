"""Durable tracing of a bounded contact write to the local CRM mock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

if TYPE_CHECKING:
    from settings import Settings

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
OUTCOMES = ("confirmed", "retryable", "failed", "uncertain")


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def envelope(body: bytes) -> dict:
    value = json.loads(body, object_pairs_hook=unique_fields)
    if not isinstance(value, dict) or set(value) != {
        "event_id",
        "correlation_id",
        "event_type",
        "schema_version",
        "payload",
    }:
        raise ValueError("invalid envelope")
    for field in ("event_id", "correlation_id"):
        if not isinstance(value[field], str) or not IDENTIFIER.fullmatch(value[field]):
            raise ValueError("invalid identity")
    if value["event_type"] != "contact.upsert" or type(value["schema_version"]) is not int:
        raise ValueError("unsupported event")
    if value["schema_version"] != 1:
        raise ValueError("unsupported schema")
    payload = value["payload"]
    if not isinstance(payload, dict) or set(payload) != {"name", "email"}:
        raise ValueError("invalid payload")
    for key, limit in (("name", 128), ("email", 254)):
        item = payload[key]
        if not isinstance(item, str) or not 1 <= len(item) <= limit or any(ord(c) < 32 for c in item):
            raise ValueError("invalid payload field")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def send(url: str, headers: dict[str, str], body: bytes, timeout: int) -> tuple[int, dict, bytes]:
    request = Request(url, data=body, headers=headers, method="PUT")
    try:
        response = build_opener(NoRedirect()).open(request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        data = response.read(65537)
        if len(data) > 65536:
            raise ValueError("target response too large")
        return response.code, dict(response.headers.items()), data


def write_log(record: dict) -> None:
    print(json.dumps(record, sort_keys=True), flush=True)


class Tracer:
    def __init__(self, settings: Settings, transport: Callable = send, log: Callable = write_log):
        self.settings, self.transport, self.log = settings, transport, log
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY, correlation_id TEXT NOT NULL, digest TEXT NOT NULL,
                    target_origin TEXT NOT NULL, operation_key TEXT NOT NULL, state TEXT NOT NULL,
                    deliveries INTEGER NOT NULL DEFAULT 0, next_retry REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY, event_id TEXT NOT NULL,
                    started_at TEXT NOT NULL, elapsed_seconds REAL,
                    outcome TEXT NOT NULL, target_status INTEGER
                );
                CREATE INDEX IF NOT EXISTS attempts_event ON attempts(event_id);
            """)

    def connect(self):
        # closing() is needed as sqlite's transaction context does not close the handle.
        return closing(sqlite3.connect(self.settings.state_db, timeout=5))

    def evidence(self, event_id: str) -> dict | None:
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            event = db.execute(
                "SELECT event_id, correlation_id, operation_key, state, deliveries, next_retry "
                "FROM events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if event is None:
                return None
            result = dict(event)
            result["attempts"] = [
                dict(row)
                for row in db.execute(
                    "SELECT attempt_id, started_at, elapsed_seconds, outcome, target_status FROM attempts "
                    "WHERE event_id=? ORDER BY rowid",
                    (event_id,),
                )
            ]
            return result

    def process(self, body: bytes) -> tuple[int, dict]:
        try:
            event = envelope(body)
        except (ValueError, UnicodeError, RecursionError):
            return 400, {"error": "invalid_event"}
        lock_path = Path(self.settings.state_db).with_suffix(".lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 503, {"error": "processing_busy"}
            return self._process(event)

    def _process(self, event: dict) -> tuple[int, dict]:
        event_id, correlation_id = event["event_id"], event["correlation_id"]
        canonical = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        key = hashlib.sha256(("trace-contact:" + event_id).encode()).hexdigest()
        with self.connect() as db:
            previous = db.execute(
                "SELECT digest, target_origin FROM events WHERE event_id=?", (event_id,)
            ).fetchone()
            if previous and previous != (digest, self.settings.target_origin):
                return 409, {"error": "event_conflict"}
            db.execute(
                "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?, 'ready', 0, 0)",
                (event_id, correlation_id, digest, self.settings.target_origin, key),
            )
            db.execute("UPDATE events SET deliveries=deliveries+1 WHERE event_id=?", (event_id,))
            db.commit()
        current = self.evidence(event_id)
        assert current is not None
        if current["state"] in ("confirmed", "failed", "uncertain"):
            return (200 if current["state"] == "confirmed" else 409), current
        if current["next_retry"] > time.time():
            return 503, current

        attempt_id = uuid.uuid4().hex
        timestamp = datetime.now(UTC).isoformat()
        with self.connect() as db:
            # Commit uncertainty and attempt identity before issuing the remote request.
            db.execute("UPDATE events SET state='uncertain' WHERE event_id=?", (event_id,))
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, NULL, 'started', NULL)",
                (attempt_id, event_id, timestamp),
            )
            db.commit()
        payload = json.dumps(
            {**event["payload"], "correlation_id": correlation_id, "event_id": event_id},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.settings.target_token,
            "X-Correlation-ID": correlation_id,
            "X-Attempt-ID": attempt_id,
            "Idempotency-Key": key,
        }
        started = time.monotonic()
        outcome, status, retry_at = "uncertain", None, 0.0
        try:
            status, response_headers, data = self.transport(
                self.settings.target_origin + "/contacts/" + key,
                headers,
                payload,
                self.settings.request_timeout,
            )
            if status in (200, 201):
                answer = json.loads(data)
                expected = json.loads(payload)
                if isinstance(answer, dict) and answer == {**expected, "id": key}:
                    outcome = "confirmed"
            elif status == 429:
                wait = next((v for k, v in response_headers.items() if k.lower() == "retry-after"), "1")
                if re.fullmatch(r"[0-9]{1,5}", wait) and int(wait) <= 3600:
                    outcome = "retryable" if len(current["attempts"]) < 3 else "failed"
                    retry_at = time.time() + max(1, int(wait))
        except (OSError, ValueError, HTTPException):
            pass
        elapsed = time.monotonic() - started
        with self.connect() as db:
            db.execute(
                "UPDATE events SET state=?, next_retry=? WHERE event_id=?", (outcome, retry_at, event_id)
            )
            db.execute(
                "UPDATE attempts SET elapsed_seconds=?, outcome=?, target_status=? WHERE attempt_id=?",
                (elapsed, outcome, status, attempt_id),
            )
            db.commit()
        record = {
            "component": "tracer",
            "stage": "target_write",
            "outcome": outcome,
            "timestamp": timestamp,
            "event_id": event_id,
            "correlation_id": correlation_id,
            "attempt_id": attempt_id,
            "elapsed_seconds": round(elapsed, 6),
        }
        try:
            self.log(record)
        except Exception:
            # Telemetry delivery cannot change a committed business result.
            pass
        result = self.evidence(event_id)
        assert result is not None
        return (200 if outcome == "confirmed" else 503 if outcome == "retryable" else 409), result

    def metrics(self) -> bytes:
        with self.connect() as db:
            counts = dict(db.execute("SELECT outcome, count(*) FROM attempts GROUP BY outcome"))
            latency = db.execute(
                "SELECT count(elapsed_seconds), coalesce(sum(elapsed_seconds), 0) FROM attempts"
            ).fetchone()
        lines = [
            "# TYPE cookbook_trace_processing_available gauge",
            "cookbook_trace_processing_available 1",
            "# TYPE cookbook_trace_target_attempts_total counter",
        ]
        lines += [
            f'cookbook_trace_target_attempts_total{{outcome="{outcome}"}} {counts.get(outcome, 0)}'
            for outcome in OUTCOMES
        ]
        lines += [
            "# TYPE cookbook_trace_target_duration_seconds summary",
            f"cookbook_trace_target_duration_seconds_count {latency[0]}",
            f"cookbook_trace_target_duration_seconds_sum {latency[1]}",
        ]
        return ("\n".join(lines) + "\n").encode()
