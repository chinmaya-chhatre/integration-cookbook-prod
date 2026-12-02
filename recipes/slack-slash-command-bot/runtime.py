"""Minimal local services for the signed Slack command demonstration."""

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
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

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


def allowed_callback(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    demo = os.environ.get("SLACK_DEMO_CALLBACK_ORIGIN")
    if demo and f"{parsed.scheme}://{parsed.netloc}" == demo:
        return parsed.path.startswith("/commands/") and not parsed.query
    return (
        parsed.scheme == "https"
        and parsed.netloc == "hooks.slack.com"
        and parsed.path.startswith("/commands/")
        and not parsed.query
    )


def accept(raw: bytes, headers: dict[str, str], now: float) -> int:
    try:
        timestamp = headers["timestamp"]
        if abs(now - int(timestamp)) > 300:
            return 403
        expected = signing.slack(raw, os.environ["SLACK_SIGNING_SECRET"], timestamp=int(timestamp)).headers[
            "X-Slack-Signature"
        ]
        if not hmac.compare_digest(expected, headers["signature"]):
            return 403
        pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            return 400
        if (
            fields["team_id"] != os.environ["SLACK_TEAM_ID"]
            or fields["command"] != os.environ["SLACK_COMMAND"]
        ):
            return 403
        incident = fields["text"].strip()
        if not re.fullmatch(r"INC-[0-9]{1,12}", incident):
            return 400
        callback = fields["response_url"]
        if not allowed_callback(callback):
            return 400
        job_id = hmac.new(
            os.environ["SLACK_SIGNING_SECRET"].encode(),
            timestamp.encode() + b":" + raw,
            hashlib.sha256,
        ).hexdigest()
        with connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO jobs (id, incident, callback, received) VALUES (?, ?, ?, ?)",
                (job_id, incident, callback, now),
            )
        return 200
    except (KeyError, ValueError, UnicodeError):
        return 400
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
    body = json.dumps(
        {"response_type": "ephemeral", "text": f"{row['incident']}: investigation in progress"}
    ).encode()
    try:
        if not allowed_callback(row["callback"]):
            state, result = "rejected", 200
        elif time.time() - row["received"] >= 1740:
            state, result = "expired", 200
        else:
            status = post(row["callback"], body, {"Content-Type": "application/json"})
            if 200 <= status < 300:
                state, result = "completed", 200
            elif status == 429 or status >= 500:
                state, result = "pending", 503
            else:
                state, result = "rejected", 200
    except OSError:
        state, result = "uncertain", 200
    with connect() as db:
        db.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job_id))
    return result


def application(role: str):
    def app(environ, start_response):
        def respond(code: int, body: bytes = b""):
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
