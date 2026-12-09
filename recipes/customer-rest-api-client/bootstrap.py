"""Local REST sync runtime and synthetic OAuth API contracts."""

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

from executor import Executor, initialize_store, job_status
from settings import load_settings


def connect(settings):
    return sqlite3.connect(settings.state_db, timeout=5)


def initialize(settings):
    initialize_store(settings)
    with connect(settings) as db:
        db.execute("CREATE TABLE IF NOT EXISTS writes (key TEXT PRIMARY KEY, digest TEXT, response TEXT)")


def dispatch(role, settings, method, path, headers, body):
    """Return a JSON response without logging credentials or customer payloads."""
    url = urlsplit(path)
    if method == "GET" and path == "/healthz":
        with connect(settings) as db:
            db.execute("SELECT 1")
        return 200, {"status": "ok", "mode": "rest-sync"}
    if role == "worker":
        if method == "POST" and path == "/jobs":
            try:
                job = json.loads(body)
                if not isinstance(job, dict) or set(job) != {"job_id", "account_group"}:
                    raise ValueError
                for value in job.values():
                    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                        raise ValueError
            except (ValueError, TypeError, UnicodeDecodeError):
                return 400, {"error": "invalid_job"}
            with connect(settings) as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT group_name FROM jobs WHERE id=?", (job["job_id"],)).fetchone()
                if prior and prior[0] != job["account_group"]:
                    return 409, {"error": "job_input_conflict"}
                db.execute(
                    "INSERT OR IGNORE INTO jobs(id, group_name) VALUES (?, ?)",
                    (job["job_id"], job["account_group"]),
                )
            return 202, job_status(settings, job["job_id"])
        if method == "GET" and url.path.startswith("/jobs/"):
            job_id = url.path.removeprefix("/jobs/")
            status = job_status(settings, job_id)
            if status:
                return 200, status
        return 404, {"error": "not_found"}

    is_source = role == "source"
    client_id = settings.source_client_id if is_source else settings.target_client_id
    secret = settings.source_client_secret if is_source else settings.target_client_secret
    scope = settings.source_scope if is_source else settings.target_scope
    token = "cookbook-source-token" if is_source else "cookbook-target-token"
    if method == "POST" and path == "/oauth/token":
        expected = "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        if not hmac.compare_digest(headers.get("Authorization", ""), expected):
            return 401, {"error": "invalid_client"}
        form = parse_qs(body.decode())
        if form != {"grant_type": ["client_credentials"], "scope": [scope]}:
            return 400, {"error": "invalid_scope_or_grant"}
        return 200, {"access_token": token, "token_type": "Bearer", "expires_in": 60, "scope": scope}
    if not hmac.compare_digest(headers.get("Authorization", ""), "Bearer " + token):
        return 401, {"error": "invalid_token"}
    if is_source and method == "GET" and url.path == "/v1/customers":
        query = parse_qs(url.query)
        if set(query) - {"group", "cursor", "limit"} or query.get("group") != ["demo"]:
            return 400, {"error": "invalid_group_or_query"}
        cursor = query.get("cursor", [""])
        if cursor not in ([""], ["page-two"]):
            return 400, {"error": "invalid_cursor"}
        first = cursor == [""]
        return 200, {
            "items": [{"id": "acct-1" if first else "acct-2", "revision": "1", "name": "Demo account"}],
            "next_cursor": "page-two" if first else None,
        }
    if not is_source and method == "GET" and path == "/v1/contacts":
        with connect(settings) as db:
            contacts = [json.loads(row[0]) for row in db.execute("SELECT response FROM writes ORDER BY key")]
        return 200, {"items": contacts}
    if not is_source and method == "POST" and path == "/v1/contacts":
        key = headers.get("Idempotency-Key", "")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
            return 400, {"error": "invalid_idempotency_key"}
        try:
            contact = json.loads(body)
            if not isinstance(contact, dict) or not isinstance(contact.get("id"), str):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            return 400, {"error": "invalid_contact"}
        digest = hashlib.sha256(body).hexdigest()
        with connect(settings) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT digest, response FROM writes WHERE key=?", (key,)).fetchone()
            if prior:
                return (200, json.loads(prior[1])) if prior[0] == digest else (409, {"error": "key_conflict"})
            response = {"id": contact["id"], "stored": True}
            db.execute("INSERT INTO writes VALUES (?, ?, ?)", (key, digest, json.dumps(response)))
        return 201, response
    return 404, {"error": "not_found"}


def serve(role):
    settings = load_settings()
    initialize(settings)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_request(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= settings.max_response_bytes:
                    code, result = 413, {"error": "request_too_large"}
                else:
                    code, result = dispatch(
                        role, settings, self.command, self.path, self.headers, self.rfile.read(length)
                    )
            except (ValueError, UnicodeDecodeError):
                code, result = 400, {"error": "invalid_request"}
            except sqlite3.Error:
                code, result = 503, {"error": "storage_unavailable"}
            payload = json.dumps(result).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = handle_request
        do_POST = handle_request

    stop = Event()
    worker = None
    if role == "worker":
        worker = Thread(target=Executor(settings).work, args=(stop,), name="customer-rest-sync")
        worker.start()
    try:
        ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
    finally:
        stop.set()
        if worker is not None:
            worker.join()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"worker", "source", "crm"}:
        raise SystemExit("Usage: python bootstrap.py worker|source|crm")
    serve(sys.argv[1])
