"""The dashboard's web server. It is read-only and has no login, so keep it on your home network.

Requests never touch the polling loop's data: the loop hands over finished documents, and the server sends them.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from .timeline import Timeline

log = logging.getLogger(__name__)
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/charts.js": ("charts.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
JSON_TYPE = "application/json; charset=utf-8"
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


class Document:
    def __init__(self, body: bytes, content_type: str):
        self.body = gzip.compress(body, 6)
        self.plain = body
        self.content_type = content_type
        self.etag = '"' + hashlib.sha256(body).hexdigest()[:20] + '"'


class Dashboard:
    def __init__(self, host: str, port: int, timeline: Timeline):
        self.timeline = timeline
        self._docs = {
            path: Document((files("wattson") / "web" / name).read_bytes(), kind) for path, (name, kind) in PAGES.items()
        }
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Wattson"
            sys_version = ""
            timeout = 30

            def do_GET(self):
                dashboard.respond(self)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass  # a line per request would drown the log

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="dashboard", daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._thread.start()
        log.info("Dashboard on port %d", self.port)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def put(self, name: str, data: dict) -> None:
        """Publish ``data`` at /api/<name>.json, replacing what was there."""
        body = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
        self._docs[f"/api/{name}.json"] = Document(body, JSON_TYPE)

    def _find(self, path: str) -> Document | None:
        if path.startswith("/api/day/") and path.endswith(".json"):
            body = self.timeline.read(path.removeprefix("/api/day/").removesuffix(".json"))
            return Document(body, JSON_TYPE) if body is not None else None
        return self._docs.get(path)

    def respond(self, req: BaseHTTPRequestHandler) -> None:
        doc = self._find(req.path.split("?")[0])
        if doc is None:
            body, status = b"Not found", 404
            req.send_response(status)
            req.send_header("Content-Type", "text/plain; charset=utf-8")
        elif req.headers.get("If-None-Match") == doc.etag:
            body = b""
            req.send_response(304)
            req.send_header("ETag", doc.etag)
        else:
            zipped = "gzip" in (req.headers.get("Accept-Encoding") or "")
            body = doc.body if zipped else doc.plain
            req.send_response(200)
            req.send_header("Content-Type", doc.content_type)
            req.send_header("ETag", doc.etag)
            req.send_header("Vary", "Accept-Encoding")
            if zipped:
                req.send_header("Content-Encoding", "gzip")
        for k, v in HEADERS.items():
            req.send_header(k, v)
        req.send_header("Content-Length", str(len(body)))
        req.end_headers()
        if req.command != "HEAD":
            req.wfile.write(body)
