"""Spot uploads: wsprnet.org (HTTP, the ALL_WSPR.TXT lines) and PSK Reporter (IPFIX over UDP)."""

import logging
import random
import re
import socket
import struct
import time
import urllib.error
import urllib.request
import uuid

from . import SOFTWARE

log = logging.getLogger(__name__)

WSPRNET_URL = "http://wsprnet.org/meptspots.php"
PSKREPORTER_HOST = ("report.pskreporter.info", 4739)


class WsprnetUploader:
    """Posts pending spots after each cycle (one multipart request, like wsprd-based skimmers); failed uploads stay
    pending and are retried with the next cycle."""

    def __init__(self, store, url: str = WSPRNET_URL):
        self.store = store
        self.url = url
        self.last_result = None   # (time, message)

    def upload(self, callsign: str, grid: str) -> int:
        rows = self.store.pending("wsprnet", limit=500)
        if not rows:
            return 0
        body_lines = "".join(r["line"] + "\n" for r in rows).encode()
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in (("call", callsign), ("grid", grid), ("version", SOFTWARE)):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="allmept"; filename="allmept.txt"\r\n'
                     f"Content-Type: text/plain\r\n\r\n".encode() + body_lines + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.url, data=b"".join(parts), method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                              "User-Agent": SOFTWARE})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode(errors="replace")
        except (urllib.error.URLError, OSError) as exc:
            self.last_result = (time.time(), f"error: {exc}")
            log.warning("wsprnet upload failed (%d spots stay pending): %s", len(rows), exc)
            return -1
        m = re.search(r"(\d+)\s+out of\s+(\d+)", text)
        summary = m.group(0) + " spots added" if m else text.strip()[:120]
        self.store.mark("wsprnet", [r["id"] for r in rows])
        self.last_result = (time.time(), summary)
        log.info("wsprnet: %s", summary)
        return len(rows)


# ------------------------------------------------------------------------------------------------- PSK Reporter

_ENTERPRISE = 30351
_RX_TEMPLATE = 0x50E2
_TX_TEMPLATE = 0x50E3


def _field(fid: int, length: int, enterprise: bool = True) -> bytes:
    if enterprise:
        return struct.pack("!HHI", 0x8000 | fid, length, _ENTERPRISE)
    return struct.pack("!HH", fid, length)


def _pad4(b: bytes) -> bytes:
    return b + b"\0" * (-len(b) % 4)


def _string(s: str) -> bytes:
    raw = s.encode("ascii", errors="replace")[:254]
    return bytes([len(raw)]) + raw


VAR = 0xFFFF
# options template: receiverCallsign, receiverLocator, decodingSoftware, antennaInformation (scope: 1 field)
RX_TEMPLATE_SET = _pad4(struct.pack("!HHHH", 3, 0, _RX_TEMPLATE, 4) + struct.pack("!H", 1) +
                        _field(2, VAR) + _field(4, VAR) + _field(8, VAR) + _field(9, VAR))
# template: senderCallsign, frequency (Hz, 4 bytes), sNR (1 byte), mode, senderLocator, informationSource (1 byte),
# flowStartSeconds (IANA 150)
TX_TEMPLATE_SET = _pad4(struct.pack("!HHHH", 2, 0, _TX_TEMPLATE, 7) +
                        _field(1, VAR) + _field(5, 4) + _field(6, 1) + _field(10, VAR) + _field(3, VAR) +
                        _field(11, 1) + _field(150, 4, enterprise=False))


def _set_length(b: bytes) -> bytes:
    return b[:2] + struct.pack("!H", len(b)) + b[4:]


RX_TEMPLATE_SET = _set_length(RX_TEMPLATE_SET)
TX_TEMPLATE_SET = _set_length(TX_TEMPLATE_SET)


def spot_record(call: str, freq_hz: int, snr: int, grid: str | None, start: int) -> bytes:
    return (_string(call) + struct.pack("!I", freq_hz) + struct.pack("!b", max(-128, min(127, snr))) +
            _string("WSPR") + _string(grid or "") + struct.pack("!B", 1) + struct.pack("!I", start))


def build_datagram(sequence: int, domain: int, rx_call: str, rx_grid: str, antenna: str, records: list[bytes],
                   with_templates: bool, now: int | None = None) -> bytes:
    body = b""
    if with_templates:
        body += RX_TEMPLATE_SET + TX_TEMPLATE_SET
    rx = _pad4(struct.pack("!HH", _RX_TEMPLATE, 0) + _string(rx_call) + _string(rx_grid) + _string(SOFTWARE) +
               _string(antenna))
    body += rx[:2] + struct.pack("!H", len(rx)) + rx[4:]
    if records:
        tx = _pad4(struct.pack("!HH", _TX_TEMPLATE, 0) + b"".join(records))
        body += tx[:2] + struct.pack("!H", len(tx)) + tx[4:]
    header = struct.pack("!HHIII", 10, 16 + len(body), int(now if now is not None else time.time()), sequence, domain)
    return header + body


class PskReporterUploader:
    """Sends pending spots at most every five minutes (randomised, not aligned to the clock), each callsign at most
    once per band and send; templates in the first three datagrams and then hourly."""

    MAX_DATAGRAM = 1400

    def __init__(self, store, address=PSKREPORTER_HOST):
        self.store = store
        self.address = address
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # one socket: a constant source port
        self.domain = random.getrandbits(32)
        self.sequence = 0
        self.datagrams = 0
        self.last_templates = 0.0
        self.next_send = time.monotonic() + random.uniform(60, 120)
        self.last_result = None

    def due(self) -> bool:
        return time.monotonic() >= self.next_send

    def send(self, callsign: str, grid: str, antenna: str) -> int:
        self.next_send = time.monotonic() + 300 + random.uniform(0, 30)
        rows = self.store.pending("pskreporter", limit=2000)
        if not rows:
            return 0
        seen, records, ids, dupes = set(), [], [], []
        for r in rows:
            key = (r["callsign"], r["band"])
            if key in seen:
                dupes.append(r["id"])
                continue
            seen.add(key)
            records.append(spot_record(r["callsign"], r["freq_hz"], r["snr"], r["locator"], r["cycle"]))
            ids.append(r["id"])
        try:
            addr = socket.getaddrinfo(*self.address, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
            sent = 0
            while sent < len(records) or sent == 0:
                templates = self.datagrams < 3 or time.monotonic() - self.last_templates > 3600
                batch = []
                while sent + len(batch) < len(records):
                    candidate = batch + [records[sent + len(batch)]]
                    if len(build_datagram(0, 0, callsign, grid, antenna, candidate, templates)) > self.MAX_DATAGRAM:
                        break
                    batch = candidate
                dgram = build_datagram(self.sequence, self.domain, callsign, grid, antenna, batch, templates)
                self.sock.sendto(dgram, addr)
                if templates:
                    self.last_templates = time.monotonic()
                self.datagrams += 1
                self.sequence += len(batch)
                sent += len(batch)
                if not batch:
                    break
        except OSError as exc:
            self.last_result = (time.time(), f"error: {exc}")
            log.warning("PSK Reporter send failed (%d spots stay pending): %s", len(records), exc)
            return -1
        self.store.mark("pskreporter", ids)
        self.store.mark("pskreporter", dupes, state=2)
        self.last_result = (time.time(), f"{len(ids)} spots sent")
        log.info("PSK Reporter: %d spots sent", len(ids))
        return len(ids)
