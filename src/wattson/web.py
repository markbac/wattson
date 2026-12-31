"""The dashboard's web server. It has no login, so keep it on your home network.

Requests never touch the polling loop's data: the loop hands over finished documents, and the server sends them.
The one thing a visitor can change is which category a device belongs to.
"""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from . import __version__, version
from .devices import DeviceStore, Refused
from .timeline import Timeline

log = logging.getLogger(__name__)
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/charts.js": ("charts.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    # For installing the page as an app on a phone.
    "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
    "/icon-apple-180.png": ("icon-apple-180.png", "image/png"),
    # The shared Neutralino UI kit, copied into web/nt/ by the kit's sync tool. Don't edit those files here.
    "/nt/nt.css": ("nt/nt.css", "text/css; charset=utf-8"),
    "/nt/nt.js": ("nt/nt.js", "text/javascript; charset=utf-8"),
    "/nt/nt-icon.svg": ("nt/nt-icon.svg", "image/svg+xml"),
}
VERSION_META = b'<meta name="nt-app-version" content="" />'
DATE_META = b'<meta name="nt-app-date" content="" />'
JSON_TYPE = "application/json; charset=utf-8"
MOST_BYTES = 2000
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; manifest-src 'self'; base-uri 'none'; form-action 'none'",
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


def page(name: str) -> bytes:
    """A file of the page. The About box shows the version, so it is written into the page here."""
    body = (files("wattson") / "web" / name).read_bytes()
    if name == "index.html":
        body = body.replace(VERSION_META, VERSION_META.replace(b'""', f'"{__version__}"'.encode()))
        built = (version.about()["built"] or "")[:10]  # the Docker build's date; unknown elsewhere
        body = body.replace(DATE_META, DATE_META.replace(b'""', f'"{built}"'.encode()))
    return body


class Dashboard:
    def __init__(
        self,
        host: str,
        port: int,
        timeline: Timeline,
        devices: DeviceStore | None = None,
        editable: bool = True,
        names: list[str] | None = None,
    ):
        self.timeline = timeline
        self.devices = devices if editable else None
        self._names = {n.lower() for n in names or []}
        self._docs = {path: Document(page(name), kind) for path, (name, kind) in PAGES.items()}
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Wattson"
            sys_version = ""
            timeout = 30

            def do_GET(self):
                dashboard.respond(self)

            do_HEAD = do_GET

            def do_POST(self):
                dashboard.change(self)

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

    def _trusted(self, req: BaseHTTPRequestHandler) -> bool:
        """Whether a change comes from this page, opened at an address of ours.
        Another website can make a browser send requests here. It can't set the custom header without asking first,
        which this server never allows, and checking the name stops one that points its own name at this machine."""
        host = (req.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        origin = req.headers.get("Origin")
        if origin is not None and origin.lower().split("://", 1)[-1] != host:
            return False
        if (
            req.headers.get("X-Wattson") != "1"
            or (req.headers.get("Content-Type") or "").split(";")[0] != "application/json"
        ):
            return False
        try:
            ipaddress.ip_address(name.strip("[]"))
            return True
        except ValueError:
            return name == "localhost" or name.endswith(".local") or name in self._names

    def change(self, req: BaseHTTPRequestHandler) -> None:
        req.close_connection = True
        # Read what was sent even when refusing it: closing on unread data can lose the answer on its way back.
        length = req.headers.get("Content-Length") or ""
        size = int(length) if length.isdecimal() and len(length) < 8 else 0
        body = req.rfile.read(min(size, 10 * MOST_BYTES))
        if req.path != "/api/device" or self.devices is None:
            return self._answer(req, 404, {"error": "Changes are turned off."})
        if not self._trusted(req):
            return self._answer(
                req, 403, {"error": "Wattson doesn't know this address. Add it under dashboard.names in config.yaml."}
            )
        try:
            if size > MOST_BYTES:
                raise Refused("That is too much to save.")
            self.devices.assign(json.loads(body))
        except Refused as e:
            return self._answer(req, 400, {"error": str(e)})
        except (ValueError, RecursionError):
            return self._answer(req, 400, {"error": "That isn't a change Wattson understands."})
        view = self.devices.view()
        self.put("devices", view)
        self._answer(req, 200, view)

    def _answer(self, req: BaseHTTPRequestHandler, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        req.send_response(status)
        req.send_header("Content-Type", JSON_TYPE)
        for k, v in HEADERS.items():
            req.send_header(k, v)
        req.send_header("Content-Length", str(len(body)))
        req.end_headers()
        req.wfile.write(body)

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
