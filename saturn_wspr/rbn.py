"""Reverse Beacon Network uploads: the upload side of RBN Aggregator 6.7 (reversebeacon.net), ported from its
decompiled .NET code (FormAggregator) and run in its "Combine Skimmers" mode against our own telnet feed.

What the Aggregator does, and so this module:
- it logs in to the skimmer's telnet feed (the call, then a password line) and reads the spot lines, which it
  parses by fixed columns (parse_spot);
- it identifies the node with an "id" message, JSON posted to id.php, when it starts and then every 5 minutes
  (every 2 after a failure). The reply sets the rules: the frequency windows the server wants, the upload interval,
  the 3-minute spot limit, the beacon list and, at times, an alternate server;
- it posts the spots that pass those rules to s.php: each spot at once when the upload interval is 0, in batches
  every interval seconds when it is positive, none when it is negative. A batch that would exceed the 3-minute
  limit is dropped and the server is told so;
- after 4 id failures in a row it switches to the backup server (port 80), and goes back to the primary an hour
  later.

Left out: the Windows UI, the FT8/FT4 decoders, secondary skimmers and the secondary server, the local user port,
the UDP statsd and HTTP status reports the server can ask for, the spot-delivery check (fb0.php), the MASTER.SCP
download (the receiver fetches its own) and the optional filters (bad calls, MASTER.SCP, notched frequencies, grid
squares, 0 dB VHF spots), which are off by default.

Deviations: when the SNTP query fails, tm is the local clock (the Aggregator then sends seconds counted from an
unset epoch); the "throttle limit exceeded" message subtracts the clock offset like the spot messages (the
Aggregator adds it).
"""

import hashlib
import json
import logging
import queue
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import SOFTWARE

log = logging.getLogger(__name__)

AGG_VERSION = "6.7"                                  # the Aggregator version whose protocol this follows
PRIMARY_URL = "http://x.reversebeacon.net:88/rx/6"
BACKUP_URL = "http://x.reversebeacon.net:80/rx/6"
KEEPALIVE_S = 300                                    # id message period
RETRY_S = 120                                        # id message period after a failure
FAILURES_TO_BACKUP = 4
BACK_TO_PRIMARY_S = 3600
THROTTLE_WINDOW_S = 180
SNTP_HOST = "time.nist.gov"
MODES = ("off", "test", "on")
VALIDATION_LEVELS = ("Minimal", "Normal", "Aggressive", "Paranoid")

# The band boxes of the Aggregator's "Combine Skimmers" tab, in its order, with the ranges it reports for them.
COMBINE_BANDS = {
    "160m": "1800.0-1900.0", "80m": "3500.0-3600.0", "60m": "5250.0-5450.0", "40m": "7000.0-7125.0",
    "30m": "10100.0-10130.0", "20m": "14000.0-14150.0", "17m": "18068.0-18095.0", "15m": "21000.0-21200.0",
    "12m": "24890.0-24920.0", "10m": "28000.0-28300.0", "6m": "50000.0-50120.0", "2m": "144000.0-144100.0",
}
# our receiver names that are not a Combine band themselves
BAND_ALIASES = {"60m-us": "60m", "10m-bcn": "10m"}

NCDXF_CALLS = ("4U1UN", "VE8AT", "W6WX", "KH6RS", "ZL6B", "VK6RBP", "JA2IGY", "RR9O", "VR2B", "4S7B",
               "ZS6DN", "5Z4B", "4X6TU", "OH2B", "CS3B", "LU4AA", "OA4B", "YV5B")
NCDXF_FREQS = ("14100", "18110", "21150", "24930", "28200")
NCDXF_TABLE = {c + f[:-3]: float(f) for c in NCDXF_CALLS for f in NCDXF_FREQS}

# NCDXF beacons send their call bare (no CQ, DE or VVV), so the CW skimmer never spots them; the beacon monitor
# hears them instead (by the schedule and the four dashes) and its hearings are posted like a skimmer's spots.
# It detects far below what can be copied: only hearings as strong as the NCDXF spots CW skimmers post are sent
# (none below 2 dB in 500 Hz among 100 RBN spots of CS3B, 2026-12-15). The monitor's SNR is in 2500 Hz, the
# skimmers' in 500 Hz.
NCDXF_MIN_SNR_500 = 2
# At that level the 10 W dash is about 5 dB above the monitor's detection threshold: a hearing posted must include it
# (one dash alone may be another signal on the frequency).
NCDXF_MIN_LEVELS = 2
NCDXF_WPM = 22
SNR_2500_TO_500 = 10 * __import__("math").log10(2500 / 500)

MODE_CODES = {
    "CW": "1", "PSK31": "10", "RTTY": "11", "BPSK": "12", "PSK63": "30", "PSK125": "31", "GMSK": "13", "FSK": "14",
    "MFSK": "16", "QPSK": "17", "RTTYM": "25", "FT8": "34", "SIM31": "35", "PSK32": "36", "ROS": "37",
    "MSK144": "38", "FSK441": "39", "PSK": "40", "QPSK31": "41", "PHONE": "2", "JT65": "21", "JT9": "32",
    "SSTV": "15", "OPERA": "33", "HELL": "22", "DOMINOEX": "23", "MT63": "24", "THOR": "26", "THROB": "27",
    "OLIVIA": "28", "CONTESTI": "29", "T10": "42", "SIM63": "43", "FT4": "45",
}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def to_json(obj) -> str:
    """JSON as .NET's DataContractJsonSerializer writes it: members in ordinal order, no spaces, "/" escaped."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).replace("/", "\\/")


def camel(call: str) -> str:
    return call[:1] + call[1:].lower()


# ------------------------------------------------------------------------------------------------- spot lines

@dataclass
class Spot:
    freq: str          # kHz as sent, e.g. "14020.0"
    khz: float
    call: str
    snr: str
    speed: str
    mode: str          # CW, RTTY, PSK31, ...
    cq: bool
    extra: str         # columns 58-62 of the line (element 7 of the posted spot)
    ft: str            # FT4/FT8 decode time (element 8, after "D:")
    beacon_key: str    # call + the leading digits of the MHz, to look the spot up in the beacon tables


def parse_spot(line: str) -> Spot | None:
    """A telnet spot line read the way the Aggregator reads it (ProcessSkimmerSpots); None if it would drop it."""
    if not line.startswith("DX de ") or len(line) <= 70 or "dB" in line[50:53]:
        return None
    i = 20
    while line[i].isdigit() or line[i] == "-":     # the frequency ends at column 24; find where it starts
        i -= 1
    ftext = line[i + 1:25]
    call = line[26:39].strip()
    words = [w for w in line[39:70].split(" ") if w]
    if len(words) < 4 or len(call) < 2 or len(ftext) < 6:
        return None
    snr, speed, mode = words[0], words[2], words[3]
    mode = {"WPM": "CW", "BPS": "RTTY"}.get(mode, mode)
    w = line[46:56]
    if "31 BPSK" in w:
        mode, speed = "PSK31", "31"
    if "63 BPSK" in w:
        mode, speed = "PSK63", "63"
    if "125BPSK" in w or "125 BPSK" in w:
        mode, speed = "PSK125", "125"
    try:
        khz = float(ftext.replace(",", "."))
    except ValueError:
        return None
    n = len(ftext)
    return Spot(freq=(ftext[:n - 3] + "." + ftext[n - 2:]).strip(), khz=khz, call=call, snr=snr, speed=speed,
                mode=mode, cq=" CQ " in line[39:70], extra=line[58:63].strip(),
                ft=line[64:68].strip() if mode in ("FT4", "FT8") else "", beacon_key=call + ftext[:n - 6].strip())


def feed_line(spotter: str, khz: float, call: str, snr_db: float, wpm: float, comment: str, t: float) -> str:
    """A spot line in the layout of our telnet feed (rbn_feed.c)."""
    hm = time.strftime("%H%M", time.gmtime(t))
    return f"DX de {spotter + '-#:':<9} {khz:8.1f}  {call:<13}{snr_db:3.0f} dB  {wpm:2.0f} WPM  {comment:<10}  {hm}Z"


def spot_type(spot: Spot, beacons: dict) -> str:
    """1 CQ, 2 other (DE), 4 call ending in /B, 3 in the server's beacon list, 5 NCDXF beacon (each overrides the
    previous)."""
    t = "1" if spot.cq else "2"
    if spot.call[-2:].upper() == "/B":
        t = "4"
    if spot.beacon_key in beacons and abs(spot.khz - beacons[spot.beacon_key]) < 5:
        t = "3"
    if spot.beacon_key in NCDXF_TABLE and abs(spot.khz - NCDXF_TABLE[spot.beacon_key]) < 5:
        t = "5"
    return t


def spot_element(spot: Spot, stype: str) -> list[str]:
    return [spot.freq, spot.call, stype, spot.snr, spot.speed, "0", MODE_CODES.get(spot.mode.upper(), "18"),
            spot.extra, "D:" + spot.ft]


@dataclass
class Window:
    start: float
    end: float
    cq: bool
    de: bool
    bcn: bool
    modes: str


def wanted(windows: list[Window], spot: Spot, beacon: bool) -> bool:
    """Whether a spot falls in one of the windows the server asked for."""
    for w in windows:
        if (w.start <= spot.khz <= w.end and ((spot.cq and w.cq) or (beacon and w.bcn) or w.de)
                and ("ALL" in w.modes or spot.mode in w.modes)):
            return True
    return False


def parse_beacons(text: str) -> dict:
    """BEACONS.CSV (frequency in kHz, call, ...): call + frequency without its last 3 characters -> frequency."""
    table = {}
    for row in text.splitlines():
        cols = row.split(",")
        if len(cols) < 2 or len(cols[0]) < 3:
            continue
        try:
            table.setdefault(cols[1] + cols[0][:-3], float(cols[0]))
        except ValueError:
            continue
    return table


# ------------------------------------------------------------------------------------------------- identity

def band_limits(cw_bands: list[str]) -> str:
    """The ranges the Aggregator reports for the Combine band boxes that match our CW bands."""
    names = {BAND_ALIASES.get(b, b) for b in cw_bands}
    return ",".join(r for name, r in COMBINE_BANDS.items() if name in names)


def fingerprint(sys_root: Path = Path("/sys")) -> str:
    """The Aggregator's computer fingerprint: MD5 of the sorted MAC addresses of the physical network interfaces
    (hex, upper case, no separators) and the serial numbers of the fixed disks."""
    items = []
    try:
        for dev in (sys_root / "class" / "net").iterdir():
            if not (dev / "device").exists():                 # virtual interfaces have no device
                continue
            mac = (dev / "address").read_text().strip().replace(":", "").upper()
            if mac and mac.strip("0"):
                items.append(mac)
    except OSError:
        pass
    try:
        for blk in (sys_root / "block").iterdir():
            try:
                if (blk / "removable").read_text().strip() != "0":
                    continue
                serial = (blk / "device" / "serial").read_text().strip()
            except OSError:
                continue
            if serial:
                items.append(serial)
    except OSError:
        pass
    if not items:
        return "No data for computer fingerprint."
    return md5_hex("".join(sorted(items)))


def sntp(host: str = SNTP_HOST, timeout: float = 3.0) -> tuple[int, float | None]:
    """Transmit time of an SNTP server: (whole seconds since 1970, exact), or (0, None) when it does not answer."""
    try:
        addr = socket.getaddrinfo(host, 123, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.connect(addr)
            s.send(b"\x1b" + bytes(47))
            data = s.recv(48)
        if len(data) >= 48 and data[0] & 7 == 4:
            sec, frac = struct.unpack("!II", data[40:48])
            return sec - 2208988800, sec + frac / 2 ** 32 - 2208988800
    except OSError:
        pass
    return 0, None


def _clean(text: str, keep: str = "a-zA-Z0-9.,") -> str:
    return re.sub(f"[^{keep}]", " ", text)


def id_message(cfg, fp: str, ntp_ok: bool, ntp_diff: int) -> dict:
    """The id message of a "Combine Skimmers" node."""
    call = _clean(cfg.callsign, "a-zA-Z0-9-/")
    version = SOFTWARE
    name = _clean(cfg.rbn_name)
    sign_in = _clean(f"Skimmer Server v.{version} is operated by {cfg.rbn_name}, {cfg.callsign}")
    limits = band_limits(cfg.cw_bands)
    return {
        "ClockNtp": ntp_ok,
        "ClockNtpDiff": ntp_diff,
        "SkimPort": str(cfg.cw_telnet_port),
        "aggVersion": AGG_VERSION,
        "bandLimits": limits,
        "cWBandLimits": "",
        "fTBandLimits": "",
        "fingerPrint": fp,
        "justCQ": "1",                    # the feed spots only calling stations (CQ, beacons)
        # The Aggregator keeps the band list without its last character here (it trims it once when storing it
        # and again when sending it): kept as it does.
        "mIXEDBandLimits": limits[:-1],
        "masterSCPFilter": "0",
        "rTTYBandLimits": "",
        "shortHash": md5_hex("hello" + sign_in + "world")[:8],
        "showIP": "1",
        "skimCall": call,
        "skimGrid": _clean(cfg.locator),
        "skimName": name,
        "skimQth": _clean(cfg.rbn_qth),
        "skimSignIn": sign_in,
        "skimValLevel": cfg.rbn_validation,
        "skimVersion": version,
        "t": "id",
    }


# ------------------------------------------------------------------------------------------------- uploader

class RbnUploader:
    """Reads our telnet feed and posts its spots to the RBN (mode "on"), or writes what it would post to
    <home>/rbn-test.jsonl (mode "test": no connection to the RBN; the server's rules are assumed)."""

    def __init__(self, home: Path, settings, primary: str = PRIMARY_URL, backup: str = BACKUP_URL,
                 telnet_host: str = "127.0.0.1", sntp_host: str = SNTP_HOST, sys_root: Path = Path("/sys")):
        self.home = home
        self.settings = settings
        self.primary, self.backup = primary, backup
        self.telnet_host = telnet_host
        self.sntp_host = sntp_host
        self.sys_root = sys_root
        self.status = {"state": "off", "message": None, "server": None, "node_id": None, "sent": 0, "dropped": 0,
                       "failed": 0, "last_post": None, "server_messages": []}
        self._reset()
        self.injected: queue.Queue = queue.Queue(maxsize=200)

    def ncdxf_spot(self, call: str, freq_hz: float, snr_2500: float, levels: int, t: float):
        """A beacon monitor hearing, posted as a spot when it is strong enough to be copied (NCDXF_MIN_SNR_500) and
        the 10 W dash came through too (NCDXF_MIN_LEVELS)."""
        cfg = self.settings.get()
        snr = round(snr_2500 + SNR_2500_TO_500)        # whole dB, as the feed shows it
        if cfg.rbn == "off" or snr < NCDXF_MIN_SNR_500 or levels < NCDXF_MIN_LEVELS:
            return
        try:
            self.injected.put_nowait(feed_line(cfg.callsign, round(freq_hz / 100) / 10, call, snr, NCDXF_WPM,
                                               "NCDXF B", t))
        except queue.Full:
            pass

    def _reset(self):
        self.base = self.primary
        self.on_primary = True
        self.alternate_until = 0.0
        self.backup_since = 0.0
        self.id_failures = 0
        self.id_ok = False
        self.next_id = 0.0
        self.windows: list[Window] = []
        self.interval = -1                 # serverUploadInterval: < 0 means the server wants no spots
        self.limit_3min = 0
        self.count_3min = 0
        self.window_start = time.monotonic()
        self.batch: list[list[str]] = []
        self.batch_calls = ""
        self.next_batch = 0.0
        self.ntp_ok, self.ntp_diff, self.time_diff = False, 0, 0.0
        self.beacons: dict = {}
        self.popup = None

    @staticmethod
    def key(cfg):
        """Settings this uploader runs with: a change reconnects it."""
        return (cfg.rbn, cfg.callsign, cfg.locator, cfg.rbn_name, cfg.rbn_qth, cfg.rbn_validation, cfg.cw_bands,
                cfg.cw_telnet_port)

    @staticmethod
    def ready(cfg) -> str | None:
        """Why the uploader cannot run with these settings, or None."""
        if cfg.rbn == "off":
            return "off"
        if not (cfg.cw and cfg.cw_bands):
            return "needs the CW skimmer"
        if not cfg.cw_telnet_port:
            return "needs the telnet feed"
        if not cfg.can_upload:
            return "needs the callsign and locator"
        return None

    # --------------------------------------------------------------------------------------------- loop

    def run(self, stopping: threading.Event):
        while not stopping.is_set():
            cfg = self.settings.get()
            why = self.ready(cfg)
            if why:
                self.status.update(state="off" if why == "off" else "waiting", message=None if why == "off" else why)
                stopping.wait(5)
                continue
            try:
                self._session(cfg, stopping)
            except OSError as exc:
                self.status.update(state="waiting", message=f"telnet feed: {exc}")
                log.info("RBN: telnet feed %s:%d: %s", self.telnet_host, cfg.cw_telnet_port, exc)
                stopping.wait(30)

    def _session(self, cfg, stopping: threading.Event):
        key = self.key(cfg)
        self._reset()
        self.status.update(sent=0, dropped=0, failed=0, last_post=None, node_id=None, server_messages=[])
        while not self.injected.empty():               # hearings from before this session
            self.injected.get_nowait()
        self.fp = fingerprint(self.sys_root)
        with socket.create_connection((self.telnet_host, cfg.cw_telnet_port), timeout=10) as sock:
            sock.sendall(f"{cfg.callsign}\r\n\r\n".encode())       # call, then the (empty) password line
            sock.settimeout(1.0)
            self.status.update(state="connecting", message=None)
            buf = b""
            while not stopping.is_set():
                cfg = self.settings.get()
                if self.key(cfg) != key:
                    log.info("RBN: settings changed, reconnecting")
                    return
                self._tick(cfg)
                while not self.injected.empty():
                    self.on_line(cfg, self.injected.get_nowait())
                try:
                    data = sock.recv(4096)
                except socket.timeout:
                    continue
                if not data:
                    raise OSError("closed by the capture")
                buf += data
                *lines, buf = buf.split(b"\n")
                for raw in lines:
                    self.on_line(cfg, raw.decode("ascii", "replace").rstrip("\r"))

    def _tick(self, cfg):
        now = time.monotonic()
        if now - self.window_start >= THROTTLE_WINDOW_S:
            self.count_3min = 0
            self.window_start = now
        if self.alternate_until and now >= self.alternate_until:
            self.alternate_until = 0.0
            self.base = self.primary
        if not self.on_primary and now - self.backup_since >= BACK_TO_PRIMARY_S:
            self.base, self.on_primary = self.primary, True
        if now >= self.next_id:
            self.send_id(cfg)
        if self.interval > 0 and now >= self.next_batch:
            self.next_batch = now + self.interval
            self.send_spots(cfg)

    # --------------------------------------------------------------------------------------------- spots

    def on_line(self, cfg, line: str):
        spot = parse_spot(line)
        if spot is None:
            return
        stype = spot_type(spot, self.beacons)
        beacon = stype in ("3", "4", "5")
        if not self.id_ok or self.interval < 0 or not wanted(self.windows, spot, beacon):
            return
        self.batch.append(spot_element(spot, stype))
        if self.interval == 0:
            self.batch_calls = camel(spot.call)
            self.send_spots(cfg)
        else:
            self.batch_calls += camel(spot.call)

    def _tm(self) -> float:
        return round(time.time() - self.time_diff, 3)

    def send_spots(self, cfg):
        if not self.batch:
            return
        count = len(self.batch)
        self.count_3min += count
        if self.count_3min > self.limit_3min:
            self.batch, self.batch_calls = [], ""
            self.status["dropped"] += count
            msg, tm = "Throttle limit exceeded", self._tm()
            month = MONTHS[time.gmtime().tm_mon - 1]
            body = {"e": cfg.callsign, "h": md5_hex(f"{month}{cfg.callsign}{msg}{tm!r}")[:8], "msg": msg,
                    "nTP": self.ntp_ok, "t": "log", "tm": tm}
            log.warning("RBN: more than %d spots in 3 minutes, %d dropped", self.limit_3min, count)
            self._post(cfg, "s.php", body)
            return
        body = {"agg": AGG_VERSION, "e": cfg.callsign, "fp": self.fp, "h": md5_hex(self.batch_calls)[:8],
                "nTP": self.ntp_ok, "s": self.batch, "t": "s", "tm": self._tm()}
        calls = " ".join(f"{e[1]}@{e[0]}" for e in self.batch)
        self.batch, self.batch_calls = [], ""
        status = self._post(cfg, "s.php", body)
        log.info("RBN: %d spot(s) posted, result %s: %s", count, status, calls)
        if status is not None and 200 <= status < 300:
            self.status["sent"] += count
        else:
            self.status["failed"] += count
        self.status["last_post"] = {"time": time.time(), "spots": count, "result": status}

    # --------------------------------------------------------------------------------------------- id

    def send_id(self, cfg):
        body = id_message(cfg, self.fp, self.ntp_ok, self.ntp_diff)
        if cfg.rbn == "test":
            self._record("id.php", body)
            reply = {"serverUploadInterval": 60, "Limit3Min": 1000, "nodeId": "test",
                     "serverMessages": ["test mode: nothing is sent; the server's rules are assumed"],
                     "spotSettings": [{"startFreq": 0, "endFreq": 1_000_000, "cq": True, "de": True, "bcn": True,
                                       "modes": "ALL"}]}
            self._apply(cfg, reply, server_epoch=int(time.time()))
            return
        now = time.monotonic()
        try:
            req = urllib.request.Request(f"{self.base}/id.php", data=to_json(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": SOFTWARE})
            with urllib.request.urlopen(req, timeout=100) as r:
                text = r.read(1_000_000).decode("utf-8", "replace")
            reply = json.loads(text)
            if not isinstance(reply, dict):
                raise ValueError("reply is not an object")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._id_failed(now, str(exc))
            return
        self.id_failures = 0
        self._apply(cfg, reply, server_epoch=int(reply.get("serverEpoch") or 0))

    def _id_failed(self, now: float, why: str):
        self.id_ok = False
        self.id_failures += 1
        self.next_id = now + RETRY_S
        self.status.update(state="error", message=f"id message failed: {why}", server=self.base)
        log.warning("RBN: id message to %s failed: %s", self.base, why)
        if self.id_failures >= FAILURES_TO_BACKUP and self.on_primary:
            self.base, self.on_primary, self.backup_since = self.backup, False, now
            self.id_failures = 0
            log.info("RBN: switched to the backup server %s", self.backup)

    def _apply(self, cfg, reply: dict, server_epoch: int):
        """Take the rules of an id reply (backgroundWorkerConnectToRBN_RunWorkerCompleted)."""
        now = time.monotonic()
        alt, minutes = reply.get("rBNServerURLAlternate"), reply.get("useAlternateRBNServerURLDuration")
        if alt and minutes and float(minutes) > 0 and not self.alternate_until:
            self.base, self.alternate_until = alt, now + float(minutes) * 60
            log.info("RBN: server asks to use %s for %s minutes", alt, minutes)
        self.windows = []
        for w in reply.get("spotSettings") or []:
            try:
                self.windows.append(Window(float(w["startFreq"]), float(w["endFreq"]), bool(w.get("cq")),
                                           bool(w.get("de")), bool(w.get("bcn")), str(w.get("modes", "")).upper()))
            except (KeyError, TypeError, ValueError):
                continue
        whole, exact = sntp(self.sntp_host) if cfg.rbn == "on" else (int(time.time()), time.time())
        self.ntp_ok = whole >= 100
        self.ntp_diff = server_epoch - whole
        self.time_diff = time.time() - exact if exact is not None else 0.0
        if cfg.rbn == "on":
            self._update_beacons(reply.get("beaconFileUrl"), reply.get("beaconFileHash"))
        try:
            interval = int(reply.get("serverUploadInterval") or 0)
            self.limit_3min = int(reply.get("Limit3Min") or 0)
        except (TypeError, ValueError):
            interval, self.limit_3min = -1, 0
        if interval > 0 and interval != self.interval:
            self.next_batch = now + interval
        self.interval = interval
        messages = [str(m) for m in reply.get("serverMessages") or []]
        popup = reply.get("popupMsg")
        if popup and popup != self.popup:
            self.popup = popup
            log.info("RBN server message: %s", popup)
        self.id_ok = True
        self.next_id = now + KEEPALIVE_S
        self.status.update(state="connected" if cfg.rbn == "on" else "test", message=None,
                           server=self.base if cfg.rbn == "on" else None, node_id=reply.get("nodeId"),
                           server_messages=messages + ([popup] if popup else []))

    def _update_beacons(self, url, digest):
        path = self.home / "BEACONS.CSV"
        try:
            current = hashlib.md5(path.read_bytes()).hexdigest() if path.exists() else ""
            if url and digest and current != digest:
                req = urllib.request.Request(url, headers={"User-Agent": SOFTWARE})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read(2_000_000)
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
            if path.exists():
                self.beacons = parse_beacons(path.read_text(errors="replace"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("RBN: beacon list: %s", exc)

    # --------------------------------------------------------------------------------------------- HTTP

    def _record(self, endpoint: str, body: dict):
        with open(self.home / "rbn-test.jsonl", "a") as f:
            f.write(json.dumps({"time": time.time(), "post": endpoint, "body": body}) + "\n")

    def _post(self, cfg, endpoint: str, body: dict) -> int | None:
        if cfg.rbn == "test":
            self._record(endpoint, body)
            return 200
        req = urllib.request.Request(f"{self.base}/{endpoint}", data=to_json(body).encode("ascii", "replace"),
                                     method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": SOFTWARE})
        try:
            with urllib.request.urlopen(req, timeout=100) as r:
                return r.status
        except urllib.error.HTTPError as exc:
            log.warning("RBN: %s: HTTP %d", endpoint, exc.code)
            return exc.code
        except (urllib.error.URLError, OSError) as exc:
            log.warning("RBN: %s: %s", endpoint, exc)
            self.status["message"] = f"could not post the spots: {exc}"
            return None
