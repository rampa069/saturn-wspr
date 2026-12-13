"""Web front end: static page plus a small JSON API (state, spots, settings)."""

import json
import logging
import mimetypes
import time
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import SOFTWARE, bands

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent / "web"


def make_handler(receiver):
    class Handler(BaseHTTPRequestHandler):
        server_version = SOFTWARE.replace(" ", "/")

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.address_string(), *args)

        def _json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/api/state":
                return self._json(self._state())
            if url.path == "/api/spots":
                limit = min(int(q.get("limit", ["300"])[0]), 2000)
                band = q.get("band", [None])[0] or None
                return self._json(receiver.store.spots(limit=limit, band=band))
            return self._static(url.path)

        def do_POST(self):
            if urlparse(self.path).path != "/api/config":
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                changes = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
                if not isinstance(changes, dict):
                    raise ValueError("expected an object")
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"errors": [f"bad request: {exc}"]}, HTTPStatus.BAD_REQUEST)
            new, errors = receiver.settings.update(changes)
            if errors:
                return self._json({"errors": errors}, HTTPStatus.BAD_REQUEST)
            return self._json({"config": asdict(new)})

        def _state(self):
            cfg = receiver.settings.get()
            def last(u):
                return {"time": u.last_result[0], "message": u.last_result[1]} if u.last_result else None
            return {
                "software": SOFTWARE,
                "now": time.time(),
                "config": asdict(cfg),
                "can_upload": cfg.can_upload,
                "status": receiver.status,
                "uploads": {"wsprnet": last(receiver.wsprnet), "pskreporter": last(receiver.pskreporter)},
                "bands": [{"name": b.name, "dial_hz": b.dial_hz} for b in bands.BANDS],
                "max_bands": bands.MAX_BANDS,
                "stats": receiver.store.stats(),
            }

        def _static(self, path):
            name = "index.html" if path in ("", "/") else path.lstrip("/")
            file = (STATIC / name).resolve()
            if STATIC not in file.parents or not file.is_file():
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            body = file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mimetypes.guess_type(file.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def serve(receiver, host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(receiver))
    server.daemon_threads = True
    return server
