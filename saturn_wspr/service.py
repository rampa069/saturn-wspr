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
from pathlib import Path

from . import bands
from .config import Config, Settings
from .decoder import Decoder, cycle_of
from .store import Store
from .uploaders import PskReporterUploader, WsprnetUploader

log = logging.getLogger(__name__)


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
        self.capture_bin = capture_bin
        self.proc: subprocess.Popen | None = None
        self.restart = threading.Event()
        self.stopping = threading.Event()
        self.cycles: queue.Queue = queue.Queue()
        self.status = {"capture": "starting", "capture_error": None, "last_cycle": None, "decoding": None,
                       "started": time.time()}
        self.settings.on_change(self._on_config_change)

    # ------------------------------------------------------------------------------------------- capture

    def _on_config_change(self, old: Config, new: Config):
        if (old.bands, old.input, old.device) != (new.bands, new.input, new.device):
            log.info("bands or input changed: restarting the capture")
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
            args = [str(self.capture_bin), "-i", cfg.input, "-o", str(self.c2_dir)]
            if cfg.device:
                args += ["-d", cfg.device]
            args += [f"{b}:{bands.BY_NAME[b].dial_hz}" for b in cfg.bands]
            log.info("starting %s", " ".join(args))
            self.restart.clear()
            started = time.monotonic()
            self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            threading.Thread(target=self._stderr_reader, args=(self.proc,), daemon=True).start()
            self.status.update(capture="running", capture_error=None)
            for line in self.proc.stdout:
                try:
                    self.cycles.put(json.loads(line))
                except json.JSONDecodeError:
                    log.warning("capture: %s", line.strip())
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
            self.status.update(decoding=None, last_cycle={
                "cycle": stamp, "start": start, "spots": total, "overflows": info.get("overflows", 0),
                "clock_offset_ms": info.get("clock_offset_ms"), "decode_seconds": round(time.monotonic() - t0, 1),
                "bands": {band: {"rms_dbfs": b.get("rms_dbfs"), "spots": len(results.get(band, ([], 0))[0])}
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

    def stop(self):
        self.stopping.set()
        self.restart.set()
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
