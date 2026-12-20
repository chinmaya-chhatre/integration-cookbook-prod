"""Durable, bounded CSV imports against an idempotent contact API."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import random
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

if TYPE_CHECKING:
    from collections.abc import Iterator

    from settings import Settings

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
HEADER = ["external_id", "name", "email", "revision"]
TERMINAL = {"succeeded", "invalid", "rejected"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, upload_id TEXT NOT NULL, digest TEXT NOT NULL,
    mapping TEXT NOT NULL, target TEXT NOT NULL, deadline REAL NOT NULL,
    max_attempts INTEGER NOT NULL, window INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued', error TEXT, staged INTEGER NOT NULL DEFAULT 0,
    token TEXT, lease_until REAL, report TEXT
);
CREATE TABLE IF NOT EXISTS rows (
    job_id TEXT NOT NULL REFERENCES jobs(id), ordinal INTEGER NOT NULL,
    external_id TEXT, status TEXT NOT NULL, error TEXT,
    payload BLOB, write_key TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0, first_sent REAL, confirmation TEXT,
    PRIMARY KEY (job_id, ordinal)
);
CREATE TABLE IF NOT EXISTS pauses (target TEXT PRIMARY KEY, until_at REAL NOT NULL);
"""


class ImportProblem(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code = code
        self.status = status
        super().__init__(code)


def encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def identifier(value: object) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ImportProblem("invalid_identifier")
    return value


def read_upload(directory: Path, upload_id: str, suffix: str, limit: int) -> bytes:
    """The trusted registry owns the directory. Callers supply only opaque IDs."""
    path = directory / (identifier(upload_id) + suffix)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            import stat

            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ImportProblem("invalid_upload")
            data = stream.read(limit + 1)
    except OSError:
        raise ImportProblem("upload_not_found", 404) from None
    if len(data) > limit:
        raise ImportProblem("file_too_large")
    return data


def registered_digest(settings: Settings, upload_id: str) -> str:
    try:
        manifest = json.loads(read_upload(settings.upload_dir, upload_id, ".json", 256))
        value = manifest["sha256"]
    except (ValueError, KeyError, TypeError):
        raise ImportProblem("invalid_upload_manifest") from None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ImportProblem("invalid_upload_manifest")
    return value


def register_upload(directory: Path, upload_id: str, source: Path, limit: int) -> str:
    """Trusted provisioning command, separate from HTTP intake."""
    identifier(upload_id)
    with source.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ImportProblem("file_too_large")
    directory.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents replacing bytes belonging to an existing upload ID.
    for suffix, content in ((".csv", data), (".json", encoded({"sha256": digest(data)}))):
        with (directory / (upload_id + suffix)).open("xb") as stream:
            os.chmod(stream.name, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    return digest(data)


def stage_rows(data: bytes, settings: Settings) -> list[dict]:
    try:
        text = data.decode("utf-8")
        csv.field_size_limit(65536)
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        if next(reader, None) != HEADER:
            raise ImportProblem("invalid_header")
        rows = []
        counts: dict[str, int] = {}
        for ordinal, cells in enumerate(reader, 1):
            if ordinal > settings.max_rows:
                raise ImportProblem("too_many_rows")
            if len(cells) != len(HEADER):
                raise ImportProblem("invalid_columns")
            row = dict(zip(HEADER, cells, strict=True))
            external_id = row["external_id"]
            counts[external_id] = counts.get(external_id, 0) + 1
            valid = (
                all(cells)
                and all(len(cell) <= settings.max_field_chars for cell in cells)
                and all(not any(ord(c) < 32 and c not in "\r\n\t" for c in cell) for cell in cells)
                and bool(IDENTIFIER.fullmatch(external_id))
                and bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", row["email"]))
                and row["revision"].isascii()
                and row["revision"].isdecimal()
                and len(row["revision"]) <= 15
                and int(row["revision"]) > 0
                and str(int(row["revision"])) == row["revision"]
            )
            row["ordinal"] = ordinal
            row["error"] = None if valid else "invalid_row"
            rows.append(row)
        for row in rows:
            if counts[row["external_id"]] > 1:
                row["error"] = "duplicate_external_id"
        return rows
    except (UnicodeError, csv.Error):
        raise ImportProblem("invalid_csv") from None


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_contact(settings: Settings, payload: bytes, key: str) -> tuple[int, dict, bytes]:
    request = Request(
        settings.target_origin + "/v1/contacts",
        data=payload,
        headers={
            "Authorization": "Bearer " + settings.target_token,
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        },
        method="POST",
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=settings.request_timeout) as response:
            return response.status, dict(response.headers), response.read(4097)
    except HTTPError as error:
        with error:
            return error.code, dict(error.headers), error.read(4097)
    except (OSError, URLError, HTTPException):
        return 0, {}, b""


def retry_time(headers: dict, attempt: int, now: float) -> float:
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), "")
    try:
        if value.isascii() and value.isdecimal() and len(value) <= 10:
            return now + int(value)
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is not None:
            return max(now, parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        pass
    return now + random.uniform(1, min(60, 2**attempt))


def refresh_report(conn: sqlite3.Connection, job_id: str) -> dict:
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    rows = conn.execute(
        "SELECT ordinal, external_id, status, attempts, error, confirmation FROM rows "
        "WHERE job_id=? ORDER BY ordinal",
        (job_id,),
    ).fetchall()
    counts = dict.fromkeys(("pending", "succeeded", "invalid", "rejected", "uncertain"), 0)
    for row in rows:
        counts[row["status"]] += 1
    status = job["status"]
    if job["staged"] and status not in {"failed", "blocked"}:
        if all(row["status"] in TERMINAL for row in rows):
            status = "completed_with_errors" if counts["invalid"] + counts["rejected"] else "completed"
    result = {
        "job_id": job_id,
        "sha256": job["digest"],
        "mapping_version": job["mapping"],
        "status": status,
        "error": job["error"],
        "total": len(rows),
        "counts": counts,
        "rows": [dict(row) for row in rows],
    }
    conn.execute("UPDATE jobs SET report=?, status=? WHERE id=?", (encoded(result), status, job_id))
    return result


class Importer:
    def __init__(self, settings: Settings):
        self.settings = settings
        with connect(settings.state_db) as conn:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)

    def submit(self, trigger: dict) -> dict:
        if not isinstance(trigger, dict) or set(trigger) != {"job_id", "upload_id", "mapping_version"}:
            raise ImportProblem("invalid_trigger")
        job_id = identifier(trigger["job_id"])
        upload_id = identifier(trigger["upload_id"])
        mapping = trigger["mapping_version"]
        if mapping != "contacts-v1" or mapping != self.settings.mapping_version:
            raise ImportProblem("unsupported_mapping")
        checksum = registered_digest(self.settings, upload_id)
        with connect(self.settings.state_db) as conn:
            existing = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if existing:
                if (existing["digest"], existing["mapping"], existing["target"]) != (
                    checksum,
                    mapping,
                    self.settings.target_origin,
                ):
                    raise ImportProblem("job_identity_conflict", 409)
            else:
                conn.execute(
                    "INSERT INTO jobs "
                    "(id, upload_id, digest, mapping, target, deadline, max_attempts, window) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        upload_id,
                        checksum,
                        mapping,
                        self.settings.target_origin,
                        time.time() + self.settings.job_timeout,
                        self.settings.max_attempts,
                        self.settings.idempotency_window,
                    ),
                )
            return refresh_report(conn, job_id)

    def report(self, job_id: str) -> dict:
        identifier(job_id)
        with connect(self.settings.state_db) as conn:
            row = conn.execute("SELECT report FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise ImportProblem("job_not_found", 404)
            return json.loads(row["report"])

    def claim(self) -> tuple[dict, str] | None:
        now = time.time()
        token = uuid.uuid4().hex
        with connect(self.settings.state_db) as conn:
            job = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') "
                "AND (token IS NULL OR lease_until<=?) "
                "AND (deadline<=? OR NOT EXISTS "
                "(SELECT 1 FROM pauses WHERE target=jobs.target AND until_at>?)) "
                "AND (staged=0 OR NOT EXISTS (SELECT 1 FROM rows WHERE job_id=jobs.id) "
                "OR EXISTS (SELECT 1 FROM rows WHERE job_id=jobs.id AND status='pending' "
                "AND next_at<=?) OR deadline<=?) ORDER BY rowid LIMIT 1",
                (now, now, now, now, now),
            ).fetchone()
            if job is None:
                return None
            conn.execute(
                "UPDATE jobs SET token=?, lease_until=?, status='running' WHERE id=?",
                (token, now + self.settings.lease_seconds, job["id"]),
            )
            return dict(job), token

    def owns(self, conn: sqlite3.Connection, job_id: str, token: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM jobs WHERE id=? AND token=? AND lease_until>?",
                (job_id, token, time.time()),
            ).fetchone()
            is not None
        )

    def stage(self, job: dict, token: str) -> None:
        data = read_upload(self.settings.upload_dir, job["upload_id"], ".csv", self.settings.max_file_bytes)
        if digest(data) != job["digest"]:
            raise ImportProblem("upload_digest_changed")
        rows = stage_rows(data, self.settings)
        with connect(self.settings.state_db) as conn:
            if not self.owns(conn, job["id"], token):
                return
            for row in rows:
                payload = encoded({key: row[key] for key in HEADER})
                key = digest(
                    encoded(["bulk-csv-import", job["target"], row["external_id"], row["revision"], "upsert"])
                )
                conn.execute(
                    "INSERT INTO rows (job_id, ordinal, external_id, status, error, payload, write_key) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        job["id"],
                        row["ordinal"],
                        row["external_id"] if IDENTIFIER.fullmatch(row["external_id"]) else None,
                        "invalid" if row["error"] else "pending",
                        row["error"],
                        payload,
                        key,
                    ),
                )
            conn.execute("UPDATE jobs SET staged=1 WHERE id=?", (job["id"],))
            refresh_report(conn, job["id"])

    def prepare(self, job: dict, token: str) -> dict | None:
        now = time.time()
        with connect(self.settings.state_db) as conn:
            if not self.owns(conn, job["id"], token):
                return None
            pause = conn.execute("SELECT until_at FROM pauses WHERE target=?", (job["target"],)).fetchone()
            if pause and pause[0] > now and job["deadline"] > now:
                return None
            row = conn.execute(
                "SELECT * FROM rows WHERE job_id=? AND status='pending' AND (next_at<=? OR ? >= ?) "
                "ORDER BY ordinal LIMIT 1",
                (job["id"], now, now, job["deadline"]),
            ).fetchone()
            if row is None:
                return None
            reason = None
            if (
                job["target"] != self.settings.target_origin
                or job["mapping"] != self.settings.mapping_version
            ):
                reason = "configuration_changed"
            elif now + self.settings.request_timeout >= job["deadline"]:
                reason = "deadline_exceeded"
            elif row["attempts"] >= job["max_attempts"]:
                reason = "attempts_exhausted"
            elif row["first_sent"] is not None and (
                now + self.settings.request_timeout >= row["first_sent"] + job["window"]
            ):
                reason = "idempotency_window_expired"
            if reason:
                conn.execute(
                    "UPDATE rows SET status='uncertain', error=? WHERE job_id=? AND ordinal=?",
                    (reason, job["id"], row["ordinal"]),
                )
                conn.execute("UPDATE jobs SET status='blocked', error=? WHERE id=?", (reason, job["id"]))
                refresh_report(conn, job["id"])
                return None
            conn.execute(
                "UPDATE rows SET attempts=attempts+1, first_sent=COALESCE(first_sent, ?) "
                "WHERE job_id=? AND ordinal=?",
                (now, job["id"], row["ordinal"]),
            )
            conn.execute(
                "UPDATE jobs SET lease_until=? WHERE id=?", (now + self.settings.lease_seconds, job["id"])
            )
            return {**dict(row), "attempts": row["attempts"] + 1}

    def record(self, job: dict, token: str, row: dict, response: tuple[int, dict, bytes]) -> bool:
        code, headers, body = response
        now = time.time()
        status, error, confirmation = "pending", "target_unavailable", None
        next_at = retry_time(headers, row["attempts"], now)
        stop = False
        if 200 <= code < 300:
            try:
                confirmation = identifier(json.loads(body)["id"])
                status, error = "succeeded", None
            except (ValueError, KeyError, TypeError, ImportProblem):
                error = "invalid_confirmation"
        elif code in {401, 403}:
            error, stop = "target_authentication", True
        elif code == 429:
            error, stop = "target_rate_limited", True
        elif code not in {0, 408, 500, 502, 503, 504}:
            status, error = "rejected", "target_rejected"
        with connect(self.settings.state_db) as conn:
            if not self.owns(conn, job["id"], token):
                return False
            if status == "pending" and (next_at >= job["deadline"] or row["attempts"] >= job["max_attempts"]):
                status, error, stop = "uncertain", "retry_budget_exhausted", True
            conn.execute(
                "UPDATE rows SET status=?, error=?, confirmation=?, next_at=? WHERE job_id=? AND ordinal=?",
                (status, error, confirmation, next_at, job["id"], row["ordinal"]),
            )
            if code == 429:
                conn.execute(
                    "INSERT INTO pauses VALUES (?, ?) ON CONFLICT(target) "
                    "DO UPDATE SET until_at=MAX(until_at, excluded.until_at)",
                    (job["target"], next_at),
                )
            if code in {401, 403} or status == "uncertain":
                conn.execute("UPDATE jobs SET status='blocked', error=? WHERE id=?", (error, job["id"]))
            refresh_report(conn, job["id"])
        return not stop

    def tick(self) -> bool:
        claimed = self.claim()
        if claimed is None:
            return False
        job, token = claimed
        try:
            if not job["staged"]:
                self.stage(job, token)
            for _ in range(self.settings.batch_size):
                row = self.prepare(job, token)
                if row is None:
                    break
                if not self.record(
                    job, token, row, send_contact(self.settings, row["payload"], row["write_key"])
                ):
                    break
        except ImportProblem as error:
            with connect(self.settings.state_db) as conn:
                if self.owns(conn, job["id"], token):
                    conn.execute(
                        "UPDATE jobs SET status='failed', error=? WHERE id=?", (error.code, job["id"])
                    )
        finally:
            with connect(self.settings.state_db) as conn:
                if self.owns(conn, job["id"], token):
                    refresh_report(conn, job["id"])
                    conn.execute("UPDATE jobs SET token=NULL, lease_until=NULL WHERE id=?", (job["id"],))
        return True
