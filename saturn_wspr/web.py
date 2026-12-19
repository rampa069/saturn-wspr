"""Web front end: static page plus a small JSON API (state, spots, settings)."""

import ipaddress
import json
import logging
import mimetypes
import time
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import SOFTWARE, bands, config, locator, ncdxf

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
            try:
                return self._get()
            except ValueError as exc:      # a bad number in the query
                return self._json({"error": f"bad request: {exc}"}, HTTPStatus.BAD_REQUEST)

        def _get(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/api/state":
                return self._json(self._state())
            if url.path == "/api/spots":
                limit = min(int(q.get("limit", ["300"])[0]), 2000)
                band = q.get("band", [None])[0] or None
                since = int(q.get("since", ["0"])[0]) or None
                return self._json(receiver.store.spots(limit=limit, band=band, since=since))
            if url.path == "/api/ncdxf":
                band = q.get("band", [None])[0] or None
                since = int(q.get("since", ["0"])[0]) or int(time.time() - 86400)
                return self._json(receiver.store.ncdxf_hearings(since, band))
            if url.path == "/api/stations":
                band = q.get("band", [None])[0] or None
                since = int(q.get("since", ["0"])[0]) or int(time.time() - 86400)
                return self._json(self._stations(since, band))
            if url.path == "/api/cw_spots":
                limit = min(int(q.get("limit", ["300"])[0]), 2000)
                band = q.get("band", [None])[0] or None
                since = int(q.get("since", ["0"])[0]) or None
                rows = receiver.store.cw_spots(limit=limit, band=band, since=since)
                for r in rows:
                    m = receiver.cty.lookup(r["callsign"]) if receiver.cty else None
                    r["country"], r["prefix"] = (m.entity.name, m.entity.prefix) if m else (None, None)
                return self._json(rows)
            if url.path == "/api/cw_map":
                band = q.get("band", [None])[0] or None
                since = int(q.get("since", ["0"])[0]) or int(time.time() - 86400)
                return self._json(self._cw_map(since, band))
            return self._static(url.path)

        def _admin(self) -> bool:
            """May this client change the settings? Only from admin_networks, and never through a Cloudflare tunnel
            (cloudflared connects from localhost, so its requests are told apart by the header Cloudflare adds)."""
            if self.headers.get("Cf-Connecting-Ip") or self.headers.get("Cf-Ray"):
                return False
            try:
                ip = ipaddress.ip_address(self.client_address[0])
                if ip.version == 6 and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
                return any(ip in n for n in config.networks(receiver.settings.get().admin_networks))
            except ValueError:
                return False

        def do_POST(self):
            if urlparse(self.path).path != "/api/config":
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            if not self._admin():
                return self._json({"errors": ["read-only: the settings can only be changed from the local network"]},
                                  HTTPStatus.FORBIDDEN)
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
                "admin": self._admin(),
                "home": locator.to_latlon(cfg.locator) if locator.valid(cfg.locator) else None,
                "status": receiver.status,
                "uploads": {"wsprnet": last(receiver.wsprnet), "pskreporter": last(receiver.pskreporter)},
                "rbn": receiver.rbn.status,
                "bands": [{"name": b.name, "label": b.label or b.name, "dial_hz": b.dial_hz,
                           "cw_centre_hz": b.cw_centre_hz} for b in bands.BANDS],
                "max_bands": bands.MAX_BANDS,
                "max_cw_bands": bands.MAX_CW_BANDS,
                "stats": receiver.store.stats(),
                "cw_stats": receiver.store.cw_stats(),
                "cw_dict": receiver.dict_path.exists(),
                "ncdxf": self._ncdxf(cfg),
            }

        @staticmethod
        def _stations(since, band):
            """WSPR stations with their map position (centre of the locator square)."""
            out = []
            for s in receiver.store.stations(since, band):
                if not locator.valid(s["locator"]):
                    continue
                s["lat"], s["lon"] = (round(v, 3) for v in locator.to_latlon(s["locator"]))
                s["bands"] = sorted(s["bands"].split(","), key=lambda b: bands.BY_NAME[b].dial_hz
                                    if b in bands.BY_NAME else 0)
                out.append(s)
            return out

        @staticmethod
        def _cw_map(since, band):
            """CW stations grouped by DXCC entity (cty.dat), placed at the entity's coordinates; and the entities
            first heard in the last 24 hours (not in the 7 days before)."""
            c = receiver.cty
            if not c:
                return {"entities": [], "new": [], "unplaced": 0, "cty": False}
            groups, unplaced = {}, 0
            for s in receiver.store.cw_stations(since, band):
                m = c.lookup(s["callsign"])
                if not m:
                    unplaced += 1
                    continue
                e = m.entity
                g = groups.setdefault(e.prefix, {"name": e.name, "prefix": e.prefix, "cont": e.cont, "lat": e.lat,
                                                 "lon": e.lon, "stations": 0, "spots": 0, "best_snr": None,
                                                 "last": 0, "bands": set(), "calls": []})
                g["stations"] += 1
                g["spots"] += s["spots"]
                g["best_snr"] = s["best_snr"] if g["best_snr"] is None else max(g["best_snr"], s["best_snr"])
                g["last"] = max(g["last"], s["last"])
                g["bands"].update(s["bands"].split(","))
                g["calls"].append((s["best_snr"], s["callsign"]))
            order = {b.name: b.dial_hz or b.cw_centre_hz for b in bands.BANDS}
            for g in groups.values():
                g["bands"] = sorted(g["bands"], key=lambda b: order.get(b, 0))
                g["calls"] = [call for _, call in sorted(g["calls"], reverse=True)[:8]]
            now = int(time.time())
            recent = receiver.store.cw_first_heard(now - 86400, now + 60)
            before = {m.entity.prefix for m in map(c.lookup, receiver.store.cw_first_heard(now - 8 * 86400,
                                                                                            now - 86400)) if m}
            new = {}
            for call, t in recent.items():
                m = c.lookup(call)
                if m and m.entity.prefix not in before and (m.entity.prefix not in new
                                                            or t < new[m.entity.prefix]["time"]):
                    new[m.entity.prefix] = {"name": m.entity.name, "prefix": m.entity.prefix, "call": call, "time": t}
            oldest = receiver.store.cw_oldest()
            return {"entities": list(groups.values()), "new": sorted(new.values(), key=lambda n: -n["time"]),
                    "unplaced": unplaced, "cty": True,
                    "history_days": round((now - 86400 - oldest) / 86400, 1) if oldest else 0}

        def _ncdxf(self, cfg):
            beacons = []
            for b in ncdxf.BEACONS:
                d = {"call": b.call, "place": b.place, "locator": b.locator}
                d["lat"], d["lon"] = locator.to_latlon(b.locator)
                if locator.valid(cfg.locator):
                    d["distance_km"], d["bearing"] = map(round, locator.distance_bearing(cfg.locator, b.locator))
                beacons.append(d)
            return {
                "beacons": beacons,
                "bands": [{"name": b.name, "label": b.label or b.name, "freq_hz": b.ncdxf_hz}
                          for b in bands.BANDS if b.ncdxf_hz],
                "heard": receiver.store.ncdxf_latest(time.time() - 3600),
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
