"""Typed command handling and local services for delayed Slack responses."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
from http import HTTPStatus
from socketserver import ThreadingMixIn
from threading import Thread
from typing import Literal, TypedDict
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from common import signing

MAX_BODY = 16_384


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        """Suppress request URLs and callback capabilities in access logs."""


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(os.environ["SLACK_STATE_DB"], timeout=0.2)
    db.row_factory = sqlite3.Row
    return db


def initialize() -> None:
    with connect() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, incident TEXT NOT NULL, callback TEXT NOT NULL,
            received REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
            dispatched INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)"""
        )
        db.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")


class Command(TypedDict):
    job_id: str
    incident: str
    callback: str


class CommandError(ValueError):
    """A rejected command with its safe HTTP status."""

    def __init__(self, status: int) -> None:
        super().__init__("Command rejected")
        self.status = status


def callback_allowed(url: str, demo_origin: str | None = None) -> bool:
    """Allow Slack capabilities or the explicitly configured local mock origin."""
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None or parsed.fragment or parsed.query:
            return False
        if not parsed.path.startswith("/commands/") or parsed.path == "/commands/":
            return False
        if demo_origin and f"{parsed.scheme}://{parsed.netloc}" == demo_origin:
            return True
        return parsed.scheme == "https" and parsed.netloc == "hooks.slack.com"
    except ValueError:
        return False


def allowed_callback(url: str) -> bool:
    return callback_allowed(url, os.environ.get("SLACK_DEMO_CALLBACK_ORIGIN"))


def verify_signature(raw: bytes, headers: dict[str, str], secret: str, now: float) -> str:
    """Authenticate the original timestamp and body before decoding form fields."""
    timestamp = headers.get("timestamp", "")
    signature = headers.get("signature", "")
    if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(now - int(timestamp)) > 300:
        raise CommandError(403)
    expected = (
        "v0="
        + hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + raw, hashlib.sha256).hexdigest()
    )
    if not signature.isascii() or not hmac.compare_digest(expected, signature):
        raise CommandError(403)
    return timestamp


def parse_command(
    raw: bytes,
    headers: dict[str, str],
    now: float,
    *,
    secret: str,
    team_id: str,
    command: str,
    demo_origin: str | None = None,
) -> Command:
    """Return a validated job without performing storage, lookup or network I/O."""
    if not 0 < len(raw) <= MAX_BODY:
        raise CommandError(413)
    timestamp = verify_signature(raw, headers, secret, now)
    try:
        pairs = parse_qsl(
            raw.decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
            max_num_fields=32,
        )
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise CommandError(400)
        if fields["team_id"] != team_id or fields["command"] != command:
            raise CommandError(403)
        incident = fields["text"].strip()
        if not re.fullmatch(r"INC-[0-9]{1,12}", incident):
            raise CommandError(400)
        callback = fields["response_url"]
        if not callback_allowed(callback, demo_origin):
            raise CommandError(400)
    except CommandError:
        raise
    except (KeyError, ValueError, UnicodeError):
        raise CommandError(400) from None
    job_id = hmac.new(secret.encode(), timestamp.encode() + b":" + raw, hashlib.sha256).hexdigest()
    return {"job_id": job_id, "incident": incident, "callback": callback}


def accept(raw: bytes, headers: dict[str, str], now: float) -> int:
    try:
        command = parse_command(
            raw,
            headers,
            now,
            secret=os.environ["SLACK_SIGNING_SECRET"],
            team_id=os.environ["SLACK_TEAM_ID"],
            command=os.environ["SLACK_COMMAND"],
            demo_origin=os.environ.get("SLACK_DEMO_CALLBACK_ORIGIN"),
        )
        with connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO jobs (id, incident, callback, received) VALUES (?, ?, ?, ?)",
                (command["job_id"], command["incident"], command["callback"], now),
            )
        return 200
    except CommandError as error:
        return error.status
    except sqlite3.Error:
        return 503


def post(url: str, body: bytes, headers: dict[str, str]) -> int:
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            return response.status
    except HTTPError as error:
        with error:
            return error.code


def dispatch_once() -> None:
    with connect() as db:
        rows = db.execute(
            "SELECT id FROM jobs WHERE dispatched = 0 AND state = 'pending' LIMIT 10"
        ).fetchall()
    for row in rows:
        body = json.dumps({"job_id": row["id"]}).encode()
        request = signing.generic(body, os.environ["HOOKSCOPE_GENERIC_SECRET"])
        try:
            status = post(
                os.environ["HOOKSCOPE_INTERNAL_URL"] + "/hooks/generic",
                request.body,
                request.all_headers(),
            )
            if 200 <= status < 300:
                with connect() as db:
                    db.execute("UPDATE jobs SET dispatched = 1 WHERE id = ?", (row["id"],))
        except OSError:
            continue


CallbackState = Literal["completed", "pending", "rejected"]


def callback_outcome(status: int) -> tuple[CallbackState, int]:
    """Translate an explicit callback response into persisted state and worker status."""
    if 200 <= status < 300:
        return "completed", 200
    if status == 429 or status >= 500:
        return "pending", 503
    return "rejected", 200


def response_body(incident: str) -> bytes:
    """Build the deterministic local lookup result with user-only visibility."""
    return json.dumps(
        {"response_type": "ephemeral", "text": f"{incident}: investigation in progress"}
    ).encode()


def deliver(job_id: str) -> int:
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return 404
        if row["state"] != "pending":
            return 200 if row["state"] != "sending" else 503
        if time.time() - row["received"] >= 1740 or row["attempts"] >= 3:
            db.execute("UPDATE jobs SET state = 'expired' WHERE id = ?", (job_id,))
            return 200
        db.execute("UPDATE jobs SET state = 'sending', attempts = attempts + 1 WHERE id = ?", (job_id,))
    time.sleep(float(os.environ.get("SLACK_LOOKUP_SECONDS", "4")))
    body = response_body(row["incident"])
    try:
        if not allowed_callback(row["callback"]):
            state, result = "rejected", 200
        elif time.time() - row["received"] >= 1740:
            state, result = "expired", 200
        else:
            status = post(row["callback"], body, {"Content-Type": "application/json"})
            state, result = callback_outcome(status)
    except OSError:
        state, result = "uncertain", 200
    with connect() as db:
        db.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job_id))
    return result


def application(role: str) -> WSGIApplication:
    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        def respond(code: int, body: bytes = b"") -> list[bytes]:
            start_response(
                f"{code} {HTTPStatus(code).phrase}",
                [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
            )
            return [body]

        path = environ.get("PATH_INFO")
        method = environ.get("REQUEST_METHOD")
        if path == "/healthz" and method == "GET":
            return respond(200, b"{}")
        if role == "callback" and path == "/messages" and method == "GET":
            if environ.get("HTTP_AUTHORIZATION") != "Bearer " + os.environ["SLACK_MOCK_TOKEN"]:
                return respond(403)
            with connect() as db:
                rows = db.execute("SELECT body FROM messages ORDER BY id").fetchall()
            return respond(200, json.dumps([json.loads(row["body"]) for row in rows]).encode())
        expected = {"ingress": "/slack/commands", "worker": "/jobs", "callback": "/commands/demo"}
        if path != expected.get(role):
            return respond(404)
        if method != "POST":
            return respond(405)
        try:
            length = int(environ.get("CONTENT_LENGTH", "0"))
            if not 0 < length <= MAX_BODY:
                return respond(413)
            body = environ["wsgi.input"].read(length)
            if len(body) != length:
                return respond(400)
            if role == "ingress":
                if environ.get("CONTENT_TYPE", "").split(";")[0] != "application/x-www-form-urlencoded":
                    return respond(415)
                return respond(
                    accept(
                        body,
                        {
                            "timestamp": environ.get("HTTP_X_SLACK_REQUEST_TIMESTAMP", ""),
                            "signature": environ.get("HTTP_X_SLACK_SIGNATURE", ""),
                        },
                        time.time(),
                    )
                )
            data = json.loads(body)
            if not isinstance(data, dict):
                return respond(400)
            if role == "worker":
                job_id = data["job_id"]
                if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{64}", job_id):
                    return respond(400)
                return respond(deliver(job_id))
            if data.get("response_type") != "ephemeral" or not isinstance(data.get("text"), str):
                return respond(400)
            with connect() as db:
                db.execute("INSERT INTO messages (body) VALUES (?)", (body.decode(),))
            return respond(200)
        except (ValueError, KeyError, TypeError, UnicodeError):
            return respond(400)
        except sqlite3.Error:
            return respond(503)

    return app


def dispatch_loop() -> None:
    while True:
        dispatch_once()
        time.sleep(0.2)


def main() -> None:
    role = sys.argv[1]
    initialize()
    if role == "dispatcher":
        Thread(target=dispatch_loop, daemon=True).start()
    with make_server(
        "0.0.0.0",
        int(os.environ.get("PORT", "8080")),
        application(role),
        server_class=ThreadedServer,
        handler_class=QuietHandler,
    ) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
