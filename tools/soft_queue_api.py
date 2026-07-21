#!/usr/bin/env python3
"""Tiny enqueue API for soft-queue (static site cannot write files)."""
from __future__ import annotations

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SOFT_QUEUE = Path("/opt/opshub/state/drama/soft-queue/soft_queue.py")
PY = sys.executable


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/health"):
            self._json(200, {"ok": True, "service": "soft-queue-api"})
            return
        if u.path == "/status":
            out = subprocess.check_output([PY, str(SOFT_QUEUE), "status"], text=True)
            self._json(200, json.loads(out))
            return
        if u.path == "/enqueue":
            qs = parse_qs(u.query)
            slug = (qs.get("slug") or [""])[0].strip()
            if not slug:
                self._json(400, {"ok": False, "error": "missing slug"})
                return
            priority = int((qs.get("priority") or ["10"])[0] or 10)
            source = (qs.get("source") or ["ui"])[0]
            note = (qs.get("note") or ["ui-enqueue"])[0]
            out = subprocess.check_output(
                [
                    PY,
                    str(SOFT_QUEUE),
                    "enqueue",
                    "--slug",
                    slug,
                    "--priority",
                    str(priority),
                    "--source",
                    source,
                    "--note",
                    note,
                ],
                text=True,
            )
            self._json(200, {"ok": True, "item": json.loads(out)})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    host, port = "0.0.0.0", 8075
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"soft-queue-api on http://{host}:{port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
