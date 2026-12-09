"""Durable, single-host REST sync execution using the configured API contracts."""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event
from urllib.parse import urlencode

from client import Client, SyncError
from settings import Settings


def database(settings: Settings) -> sqlite3.Connection:
    db = sqlite3.connect(settings.state_db, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def initialize_store(settings: Settings) -> None:
    with closing(database(settings)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, group_name TEXT NOT NULL)")
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        additions = {
            "state": "TEXT NOT NULL DEFAULT 'queued'",
            "deadline": "REAL",
            "cursor": "TEXT",
            "page": "TEXT",
            "seen": "TEXT NOT NULL DEFAULT '[]'",
            "pages": "INTEGER NOT NULL DEFAULT 0",
            "read_attempts": "INTEGER NOT NULL DEFAULT 0",
            "error": "TEXT",
            "config_id": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        db.execute(
            "CREATE TABLE IF NOT EXISTS operations (key TEXT PRIMARY KEY, payload BLOB NOT NULL, "
            "sent_at REAL, attempts INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS job_operations (job_id TEXT, key TEXT, PRIMARY KEY(job_id, key))"
        )


def job_status(settings: Settings, job_id: str) -> dict | None:
    with closing(database(settings)) as db:
        row = db.execute("SELECT id, state, pages, error FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        count = db.execute(
            "SELECT count(*) FROM job_operations j JOIN operations o USING(key) "
            "WHERE j.job_id=? AND o.done=1",
            (job_id,),
        ).fetchone()[0]
    return {
        "job_id": row["id"],
        "state": row["state"],
        "pages": row["pages"],
        "contacts": count,
        "error": row["error"],
        "executor_available": True,
    }


def checked_text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or any(ord(c) < 32 for c in value):
        raise SyncError("invalid_record")
    return value


def validate_page(value: dict, settings: Settings, seen: list[str]) -> dict:
    if set(value) != {"items", "next_cursor"} or not isinstance(value["items"], list):
        raise SyncError("invalid_page")
    if len(value["items"]) > settings.page_size:
        raise SyncError("page_too_large")
    cursor = value["next_cursor"]
    if cursor is not None:
        checked_text(cursor, 2048)
        if cursor in seen:
            raise SyncError("cursor_repeated")
    records = []
    identities = set()
    for item in value["items"]:
        if not isinstance(item, dict) or set(item) != {"id", "revision", "name"}:
            raise SyncError("invalid_record")
        record = {
            key: checked_text(item[key], 200 if key == "name" else 128) for key in ("id", "revision", "name")
        }
        identity = (record["id"], record["revision"])
        if identity in identities:
            raise SyncError("duplicate_page_record")
        identities.add(identity)
        records.append(record)
    return {"items": records, "next_cursor": cursor}


class Executor:
    def __init__(self, settings: Settings, client: Client | None = None):
        self.settings = settings
        self.client = client or Client(settings)
        self.clock = self.client.clock
        public_config = {
            key: value for key, value in vars(settings).items() if "secret" not in key and key != "state_db"
        }
        self.config_id = hashlib.sha256(json.dumps(public_config, sort_keys=True).encode()).hexdigest()

    def read_job(self, job_id: str) -> sqlite3.Row:
        with closing(database(self.settings)) as db:
            return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def count_read(self, job_id: str) -> None:
        with closing(database(self.settings)) as db, db:
            updated = db.execute(
                "UPDATE jobs SET read_attempts=read_attempts+1 WHERE id=? AND read_attempts < ?",
                (job_id, self.settings.max_attempts),
            )
            if not updated.rowcount:
                raise SyncError("page_attempts_exhausted")

    def intent(self, job_id: str, record: dict) -> tuple[str, bytes, bool]:
        scope = [
            "customer-rest-api-client",
            self.settings.source_origin,
            self.settings.source_client_id,
            self.settings.source_scope,
            self.settings.target_origin,
            self.settings.target_client_id,
            self.settings.target_scope,
            record["id"],
            record["revision"],
            "contact",
        ]
        key = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
        payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        with closing(database(self.settings)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO operations(key,payload) VALUES(?,?)", (key, payload))
            row = db.execute("SELECT payload,done FROM operations WHERE key=?", (key,)).fetchone()
            if bytes(row["payload"]) != payload:
                raise SyncError("operation_payload_conflict")
            db.execute("INSERT OR IGNORE INTO job_operations VALUES(?,?)", (job_id, key))
        return key, bytes(row["payload"]), bool(row["done"])

    def before_write(self, key: str) -> None:
        with closing(database(self.settings)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT sent_at,attempts FROM operations WHERE key=?", (key,)).fetchone()
            if (
                row["sent_at"] is not None
                and self.clock() >= row["sent_at"] + self.settings.idempotency_window
            ):
                raise SyncError("idempotency_window_expired", True)
            if row["attempts"] >= self.settings.max_attempts:
                raise SyncError("write_attempts_exhausted", row["sent_at"] is not None)
            db.execute(
                "UPDATE operations SET sent_at=COALESCE(sent_at,?),attempts=attempts+1 WHERE key=?",
                (self.clock(), key),
            )

    def sync(self, job_id: str) -> None:
        while True:
            job = self.read_job(job_id)
            self.client.remaining(job["deadline"])
            if job["pages"] >= self.settings.max_pages:
                raise SyncError("page_limit_exceeded")
            if job["page"] is None:
                query = {"group": job["group_name"], "limit": self.settings.page_size}
                if job["cursor"] is not None:
                    query["cursor"] = job["cursor"]
                value = self.client.api(
                    "source",
                    "/v1/customers?" + urlencode(query),
                    job["deadline"],
                    before_send=lambda: self.count_read(job_id),
                )
                page = validate_page(value, self.settings, json.loads(job["seen"]))
                with closing(database(self.settings)) as db, db:
                    db.execute("UPDATE jobs SET page=? WHERE id=?", (json.dumps(page), job_id))
            else:
                page = json.loads(job["page"])
            for record in page["items"]:
                self.client.remaining(job["deadline"])
                key, payload, done = self.intent(job_id, record)
                if done:
                    continue
                result = self.client.api(
                    "target",
                    "/v1/contacts",
                    job["deadline"],
                    payload,
                    key,
                    before_send=lambda key=key: self.before_write(key),
                )
                if result.get("id") != record["id"] or result.get("stored") is not True:
                    raise SyncError("write_result_unconfirmed", True)
                with closing(database(self.settings)) as db, db:
                    db.execute("UPDATE operations SET done=1 WHERE key=?", (key,))
            self.client.remaining(job["deadline"])
            cursor = page["next_cursor"]
            seen = json.loads(job["seen"])
            if cursor is not None:
                seen.append(cursor)
            with closing(database(self.settings)) as db, db:
                db.execute(
                    "UPDATE jobs SET cursor=?,page=NULL,seen=?,pages=pages+1,read_attempts=0,state=? "
                    "WHERE id=?",
                    (cursor, json.dumps(seen), "completed" if cursor is None else "running", job_id),
                )
            if cursor is None:
                return

    def run_once(self) -> bool:
        # The OS releases this lock on a crash. All executor processes sharing the
        # local SQLite volume use the same lock, including container restarts.
        lock_path = Path(self.settings.state_db).resolve().with_suffix(".executor.lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            with closing(database(self.settings)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                job = db.execute(
                    "SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY rowid LIMIT 1"
                ).fetchone()
                if job is None:
                    return False
                db.execute(
                    "UPDATE jobs SET state='running',deadline=COALESCE(deadline,?),"
                    "config_id=COALESCE(config_id,?) WHERE id=?",
                    (self.clock() + self.settings.job_timeout, self.config_id, job["id"]),
                )
            try:
                if job["config_id"] is not None and job["config_id"] != self.config_id:
                    raise SyncError("configuration_changed")
                self.sync(job["id"])
            except SyncError as error:
                with closing(database(self.settings)) as db, db:
                    pending = db.execute(
                        "SELECT count(*) FROM job_operations j JOIN operations o USING(key) "
                        "WHERE j.job_id=? AND o.sent_at IS NOT NULL AND o.done=0",
                        (job["id"],),
                    ).fetchone()[0]
                    db.execute(
                        "UPDATE jobs SET state=?,error=? WHERE id=?",
                        ("uncertain" if error.uncertain or pending else "failed", str(error), job["id"]),
                    )
            return True

    def work(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                if self.run_once():
                    continue
            except sqlite3.Error:
                # Storage failure leaves the durable checkpoint available for recovery.
                pass
            stop.wait(0.25)
