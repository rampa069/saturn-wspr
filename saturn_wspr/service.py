"""The receiver service: supervises wspr-capture, decodes each cycle, stores and uploads the spots."""

import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import SOFTWARE, bands, cty, ncdxf
from .config import Config, Settings
from .decoder import Decoder, cycle_of
from .rbn import RbnUploader
from .store import Store
from .uploaders import PskReporterUploader, WsprnetUploader

log = logging.getLogger(__name__)

MASTER_SCP_URL = "https://www.supercheckpartial.com/MASTER.SCP"
DICT_MAX_AGE = 7 * 86400          # MASTER.SCP and cty.dat are fetched again after a week


def find_tool(name: str, explicit: str | None = None) -> Path:
    candidates = [explicit] if explicit else []
    here = Path(__file__).resolve().parent
    candidates += [here.parent / "build" / name, here / "bin" / name, f"/usr/libexec/saturn-wspr/{name}",
                   f"/usr/local/libexec/saturn-wspr/{name}", shutil.which(name)]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    raise FileNotFoundError(f"{name} not found (build it with CMake, or set its path)")


class Receiver:
    def __init__(self, home: Path, capture_bin: Path, wsprd_bin: Path):
        self.home = home
        self.c2_dir = home / "c2"
        self.c2_dir.mkdir(parents=True, exist_ok=True)
        self.settings = Settings(home / "config.json")
        self.store = Store(home / "spots.db")
        self.decoder = Decoder(wsprd_bin, home / "wsprd")
        self.wsprnet = WsprnetUploader(self.store)
        self.pskreporter = PskReporterUploader(self.store)
        self.rbn = RbnUploader(home, self.settings)
        self.capture_bin = capture_bin
        self.proc: subprocess.Popen | None = None
        self.restart = threading.Event()
        self.stopping = threading.Event()
        self.cycles: queue.Queue = queue.Queue()
        self.dict_path = home / "master.scp"
        self.cty_path = home / "cty.dat"
        self.cty: cty.Cty | None = None
        self._load_cty()
        self.status = {"capture": "starting", "capture_error": None, "last_cycle": None, "decoding": None,
                       "started": time.time(), "cw": None}
        self.settings.on_change(self._on_config_change)

    # ------------------------------------------------------------------------------------------- capture

    @staticmethod
    def _capture_key(c: Config):
        """The settings wspr-capture is started with: a change restarts it."""
        return (c.bands, c.input, c.device, c.cw, c.cw_bands, c.cw_telnet_port, c.callsign if c.cw_telnet_port else "",
                c.ncdxf)

    def _capture_args(self, cfg: Config) -> list[str]:
        args = [str(self.capture_bin), "-i", cfg.input, "-o", str(self.c2_dir)]
        if cfg.device:
            args += ["-d", cfg.device]
        if not cfg.wide:
            return args + [f"{b}:{bands.BY_NAME[b].dial_hz}" for b in cfg.bands if bands.BY_NAME[b].wspr]
        # wide capture: 192 kHz per band; CW decoded on cw_bands (CW centre 0 elsewhere), the NCDXF beacon monitored
        # where the stream covers one
        args += ["-r", "192000"]
        cw = cfg.cw and cfg.cw_bands
        if cw:
            args.append("-c")
            if self.dict_path.exists():
                args += ["-D", str(self.dict_path)]
            if cfg.cw_telnet_port:
                args += ["-T", str(cfg.cw_telnet_port), "-s", cfg.callsign or "NOCALL"]
        for name in cfg.bands:
            b = bands.BY_NAME[name]
            arg = f"{name}:{b.dial_hz}:{b.ddc_hz}:{b.cw_centre_hz if cw and name in cfg.cw_bands else 0}"
            if cfg.ncdxf and b.ncdxf_hz:
                arg += f":{b.ncdxf_hz}"
            args.append(arg)
        return args

    def _on_config_change(self, old: Config, new: Config):
        if self._capture_key(old) != self._capture_key(new):
            log.info("capture settings changed: restarting the capture")
            self.restart.set()
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(signal.SIGTERM)

    def _capture_loop(self):
        backoff = 5
        while not self.stopping.is_set():
            cfg = self.settings.get()
            if not cfg.bands:
                self.status["capture"] = "no bands selected"
                self.restart.wait(5)
                self.restart.clear()
                continue
            args = self._capture_args(cfg)
            log.info("starting %s", " ".join(args))
            self.restart.clear()
            started = time.monotonic()
            self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            threading.Thread(target=self._stderr_reader, args=(self.proc,), daemon=True).start()
            self.status.update(capture="running", capture_error=None)
            for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("capture: %s", line.strip())
                    continue
                if "cycle" in msg:
                    self.cycles.put(msg)
                elif isinstance(msg.get("cw"), dict) and "call" in msg["cw"]:
                    self._cw_spot(msg["cw"])
                elif isinstance(msg.get("bcn"), dict):
                    self._beacon_slot(msg["bcn"])
            rc = self.proc.wait()
            if self.stopping.is_set():
                break
            if self.restart.is_set():
                continue
            backoff = 5 if time.monotonic() - started > 300 else min(backoff * 2, 300)
            self.status["capture"] = f"stopped (exit {rc}), retrying in {backoff} s"
            log.warning("wspr-capture exited with %d; restarting in %d s", rc, backoff)
            self.stopping.wait(backoff)

    def _stderr_reader(self, proc):
        for line in proc.stderr:
            line = line.strip()
            log.info("capture: %s", line)
            if "held by" in line or "read:" in line or "RX start" in line or "Device" in line:
                self.status["capture_error"] = line.removeprefix("wspr-capture: ")

    def _beacon_slot(self, slot: dict):
        if os.environ.get("SATURN_WSPR_BCN_RAW"):      # envelopes for tuning ncdxf.analyse
            with open(self.home / "bcn-raw.jsonl", "a") as f:
                f.write(json.dumps(slot) + "\n")
        try:
            h = ncdxf.analyse(slot)
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("beacon slot %s: %s", slot.get("band"), exc)
            return
        if h:
            self.store.add_ncdxf(h.time, h.band, h.beacon.call, h.snr, h.levels)
            self.rbn.ncdxf_spot(h.beacon.call, slot["freq_hz"] + slot.get("df", 0), h.snr, h.levels, h.time)

    def _cw_spot(self, spot: dict):
        try:
            self.store.add_cw_spot(spot)
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("CW spot %s: %s", spot, exc)
            return
        log.info("CW %s %s %.1f kHz %s dB %s wpm", spot["band"], spot["call"], spot["freq_hz"] / 1e3,
                 spot.get("snr"), spot.get("wpm"))

    def _dict_loop(self):
        """Fetch MASTER.SCP (the contest call list the skimmer uses to trust a call) and cty.dat (the DXCC entity of a
        call, for the CW page) when missing or a week old."""
        while not self.stopping.is_set():
            cfg = self.settings.get()
            failed = False
            if cfg.cw and cfg.cw_update_dict:
                for url, path, min_size in ((MASTER_SCP_URL, self.dict_path, 10_000), (cty.URL, self.cty_path, 50_000)):
                    age = time.time() - path.stat().st_mtime if path.exists() else None
                    if age is not None and age <= DICT_MAX_AGE:
                        continue
                    try:
                        self._download(url, path, min_size)
                    except (OSError, ValueError) as exc:
                        log.warning("%s download failed: %s", path.name, exc)
                        failed = True
                        continue
                    if path == self.cty_path:
                        self._load_cty()
                    elif age is None:   # the running capture started without MASTER.SCP
                        self._restart_capture()
            self.stopping.wait(3600 if failed else 6 * 3600)

    @staticmethod
    def _download(url: str, path: Path, min_size: int):
        req = urllib.request.Request(url, headers={"User-Agent": SOFTWARE})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read(4_000_000)
        if len(data) < min_size or b"\n" not in data:
            raise ValueError(f"unexpected content ({len(data)} bytes)")
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        log.info("%s updated (%d bytes)", path.name, len(data))

    def _load_cty(self):
        if not self.cty_path.exists():
            return
        try:
            self.cty = cty.Cty(self.cty_path.read_text(errors="replace"))
        except (OSError, ValueError) as exc:
            log.warning("cty.dat: %s", exc)

    def _prune_loop(self):
        """Delete old spots, cycles and beacon hearings (keep_days) at start and then once a day."""
        while not self.stopping.is_set():
            days = self.settings.get().keep_days
            if days:
                try:
                    deleted = self.store.prune(time.time() - days * 86400)
                    if any(deleted.values()):
                        log.info("deleted data older than %d days: %s", days,
                                 ", ".join(f"{n} {t}" for t, n in deleted.items() if n))
                except Exception as exc:     # sqlite3.Error and the like: try again tomorrow
                    log.warning("pruning the database failed: %s", exc)
            self.stopping.wait(86400)

    def _restart_capture(self):
        self.restart.set()
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)

    # ------------------------------------------------------------------------------------------- decoding

    def _decode_loop(self):
        while not self.stopping.is_set():
            try:
                info = self.cycles.get(timeout=1)
            except queue.Empty:
                self._maybe_send_pskreporter()
                continue
            cfg = self.settings.get()
            start = info["start"]
            stamp = info["cycle"]
            files = {}
            for band, b in info["bands"].items():
                if "rms_dbfs" not in b:          # a receiver without WSPR (10 m beacons)
                    continue
                self.store.add_cycle(start, band, rms_dbfs=b.get("rms_dbfs"))
                path = self.c2_dir / band / f"{stamp}.c2"
                if path.exists():
                    files[band] = path
            self.status["decoding"] = stamp
            t0 = time.monotonic()
            results = self.decoder.decode_cycle(files, cfg.wsprd_options, cfg.locator or None, cfg.keep_c2)
            total = 0
            for band, (spots, seconds) in results.items():
                for s in spots:
                    s.cycle = start
                self.store.add_spots(spots, upload=cfg.can_upload)
                self.store.add_cycle(start, band, spots=len(spots), decode_seconds=round(seconds, 2))
                total += len(spots)
            self.status["cw"] = info.get("cw")
            self.status.update(decoding=None, last_cycle={
                "cycle": stamp, "start": start, "spots": total, "overflows": info.get("overflows", 0),
                "clock_offset_ms": info.get("clock_offset_ms"), "decode_seconds": round(time.monotonic() - t0, 1),
                "bands": {band: {"rms_dbfs": b.get("rms_dbfs"), "spots": len(results.get(band, ([], 0))[0]),
                                 "cw_stations": b.get("cw_stations")}
                          for band, b in info["bands"].items()}})
            log.info("cycle %s: %d spots", stamp, total)
            if cfg.can_upload and cfg.upload_wsprnet:
                self.wsprnet.upload(cfg.callsign, cfg.locator)
            self._maybe_send_pskreporter()
            self._cleanup_stale_c2(start)

    def _maybe_send_pskreporter(self):
        cfg = self.settings.get()
        if cfg.can_upload and cfg.upload_pskreporter and self.pskreporter.due():
            self.pskreporter.send(cfg.callsign, cfg.locator, cfg.antenna)

    def _cleanup_stale_c2(self, current: int):
        """Remove .c2 files older than an hour (left over when keep_c2 was on, or from a crash)."""
        if self.settings.get().keep_c2:
            return
        for f in self.c2_dir.glob("*/*.c2"):
            c = cycle_of(f.name)
            if c is not None and c < current - 3600:
                f.unlink(missing_ok=True)

    # ------------------------------------------------------------------------------------------- lifecycle

    def start(self):
        threading.Thread(target=self._capture_loop, name="capture", daemon=True).start()
        threading.Thread(target=self._decode_loop, name="decode", daemon=True).start()
        threading.Thread(target=self._dict_loop, name="master-scp", daemon=True).start()
        threading.Thread(target=self._prune_loop, name="prune", daemon=True).start()
        threading.Thread(target=self.rbn.run, args=(self.stopping,), name="rbn", daemon=True).start()

    def stop(self):
        self.stopping.set()
        self.restart.set()
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
