"""Serve the tracing handler and its restricted evidence endpoints."""

import hashlib
import hmac
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from settings import load_settings
from trace_core import IDENTIFIER, Tracer


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, value, content_type="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        tracer = self.server.tracer
        if self.path == "/healthz":
            self.reply(200, {"status": "ready", "processing_available": True})
        elif self.path == "/metrics":
            self.reply(200, tracer.metrics(), "text/plain; version=0.0.4")
        elif self.path.startswith("/events/") and IDENTIFIER.fullmatch(self.path[8:]):
            self.reply(200, tracer.evidence(self.path[8:]) or {})
        else:
            self.reply(404, {})

    def do_POST(self):
        self.close_connection = True
        if self.path != "/events":
            self.reply(404, {})
            return
        tracer = self.server.tracer
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
            self.reply(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= tracer.settings.max_body_bytes:
            self.reply(413, {"error": "body_too_large"})
            return
        self.connection.settimeout(tracer.settings.request_timeout)
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                self.reply(400, {"error": "incomplete_body"})
                return
            signature = hmac.new(tracer.settings.trigger_secret.encode(), body, hashlib.sha256).hexdigest()
            supplied = self.headers.get("X-Signature", "")
            if len(supplied) != 64 or not supplied.isascii() or not hmac.compare_digest(signature, supplied):
                self.reply(401, {"error": "invalid_signature"})
                return
            status, value = tracer.process(body)
        except (OSError, sqlite3.Error):
            self.reply(503, {"error": "storage_or_request_unavailable"})
            return
        self.reply(status, value)

    def log_message(self, format, *args):
        pass


def main():
    settings = load_settings()
    tracer = Tracer(settings)
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.tracer = tracer
    server.serve_forever()


if __name__ == "__main__":
    main()
