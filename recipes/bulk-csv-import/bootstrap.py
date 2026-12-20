"""Private HTTP intake and background execution for the CSV demonstration."""

import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from csv_crm import CRM
from csv_runtime import Importer, ImportProblem


def dispatch(service, method, path, payload=b"", headers=None):
    headers = headers or {}
    if method == "GET" and path == "/healthz":
        return 200, {"status": "ready", "executor_available": isinstance(service, Importer)}
    if isinstance(service, Importer):
        if method == "POST" and path == "/jobs":
            try:
                trigger = json.loads(payload)
            except ValueError:
                raise ImportProblem("invalid_json") from None
            report = service.submit(trigger)
            return 202, {"job_id": report["job_id"], "status": report["status"]}
        if method == "GET" and path.startswith("/jobs/"):
            return 200, service.report(path.removeprefix("/jobs/"))
    elif method == "POST" and path == "/v1/contacts":
        return service.write(headers.get("Authorization", ""), headers.get("Idempotency-Key", ""), payload)
    return 404, {"error": "not_found"}


def server_for(service, address):
    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            try:
                limit = 4096 if isinstance(service, Importer) else 2 * 1024 * 1024
                length = self.headers.get("Content-Length", "0")
                if (
                    not length.isascii()
                    or not length.isdecimal()
                    or len(length) > 10
                    or int(length) > limit
                    or self.headers.get("Transfer-Encoding")
                    or len(self.headers.get_all("Content-Length", [])) > 1
                ):
                    raise ImportProblem("invalid_content_length", 413)
                self.connection.settimeout(5)
                payload = self.rfile.read(int(length))
                if len(payload) != int(length):
                    raise ImportProblem("incomplete_request")
                code, result = dispatch(service, self.command, self.path, payload, self.headers)
            except ImportProblem as error:
                code, result = error.status, {"error": error.code}
            except (OSError, sqlite3.Error):
                code, result = 503, {"error": "service_unavailable"}
            body = json.dumps(result).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        do_GET = handle_request
        do_POST = handle_request

        def log_message(self, *_args):
            pass

    return ThreadingHTTPServer(address, Handler)


def execute(importer, stop):
    while not stop.is_set():
        try:
            importer.tick()
        except (OSError, sqlite3.Error):
            # Persisted intent and leases let a later iteration recover safely.
            pass
        stop.wait(0.25)


def main():
    from settings import load_settings

    settings = load_settings()
    role = sys.argv[1] if len(sys.argv) == 2 else ""
    if role not in {"importer", "crm"}:
        raise SystemExit("Expected importer or crm")
    service = Importer(settings) if role == "importer" else CRM(settings.state_db, settings.target_token)
    stop = threading.Event()
    worker = None
    if isinstance(service, Importer):
        worker = threading.Thread(target=execute, args=(service, stop), daemon=True)
        worker.start()
    try:
        with server_for(service, ("0.0.0.0", 8080 if role == "importer" else 9000)) as server:
            server.serve_forever()
    finally:
        stop.set()
        if worker:
            worker.join(timeout=settings.request_timeout + 1)


if __name__ == "__main__":
    main()
