"""Start the configuration bootstrap while processing is under development."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from settings import load_settings


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body = json.dumps({"status": "ready", "processing_available": False}).encode()
            content_type = "application/json"
            status = 200
        elif self.path == "/metrics":
            body = (
                b"# HELP cookbook_trace_processing_available Whether event processing is available.\n"
                b"# TYPE cookbook_trace_processing_available gauge\n"
                b"cookbook_trace_processing_available 0\n"
            )
            content_type = "text/plain; version=0.0.4"
            status = 200
        else:
            body, content_type, status = b"{}", "application/json", 404
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # Close without buffering an untrusted body or claiming acceptance.
        self.close_connection = True
        body = b'{"error":"processing_unavailable"}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def main():
    load_settings()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
