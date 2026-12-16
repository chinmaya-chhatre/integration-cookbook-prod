"""Configuration-only service entry points while import execution is under construction."""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from settings import load_settings


def dispatch(method, path):
    if method == "GET" and path == "/healthz":
        return 200, {"status": "configured", "executor_available": False}
    return 503, {"error": "import_runtime_unavailable"}


def main():
    load_settings()
    role = sys.argv[1] if len(sys.argv) == 2 else ""
    if role not in {"importer", "crm"}:
        raise SystemExit("Expected importer or crm")

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            code, payload = dispatch(self.command, self.path)
            body = json.dumps(payload).encode()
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

    ThreadingHTTPServer(("0.0.0.0", 8080 if role == "importer" else 9000), Handler).serve_forever()


if __name__ == "__main__":
    main()
