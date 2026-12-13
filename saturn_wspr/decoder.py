"""Run wsprd on each band's .c2 file of a cycle and turn its output into spots."""

import calendar
import logging
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import bands, locator
from .store import Spot

log = logging.getLogger(__name__)

_C2_NAME = re.compile(r"^(\d{6})_(\d{4})\.c2$")
_CALL = re.compile(r"^<?([A-Z0-9/]+)>?$")


def cycle_of(name: str) -> int | None:
    """'261213_1302.c2' -> Unix time of 2026-12-13 13:02 UTC."""
    m = _C2_NAME.match(name)
    if not m:
        return None
    d, t = m.groups()
    return calendar.timegm((2000 + int(d[:2]), int(d[2:4]), int(d[4:6]), int(t[:2]), int(t[2:]), 0))


def parse_all_wspr(line: str, rx_locator: str | None) -> Spot | None:
    """Parse one ALL_WSPR.TXT line written by wsprd:
    date time snr dt freq_MHz <message: call [locator] dBm> drift sync ipass blocksize jitter decodetype nhardmin
    cycles metric."""
    f = line.split()
    if len(f) < 5 + 2 + 9:
        return None
    try:
        snr, dt, freq_mhz = int(float(f[2])), float(f[3]), float(f[4])
        drift = int(f[-9])
    except ValueError:
        return None
    msg = f[5:-9]
    call_m = _CALL.match(msg[0])
    if not call_m:
        return None
    call = call_m.group(1)
    grid = msg[1] if len(msg) == 3 and locator.valid(msg[1]) else None
    try:
        dbm = int(msg[-1])
    except ValueError:
        dbm = None
    freq_hz = round(freq_mhz * 1e6)
    dist = bearing = None
    if grid and rx_locator and locator.valid(rx_locator):
        dist, bearing = locator.distance_bearing(rx_locator, grid)
    stamp = f[0] + "_" + f[1] + ".c2"
    return Spot(cycle=cycle_of(stamp) or 0, band=bands.band_of(freq_hz) or "?", freq_hz=freq_hz, snr=snr, dt=dt,
                drift=drift, callsign=call, locator=grid, dbm=dbm, distance_km=dist, bearing=bearing,
                line=line.rstrip("\n"))


class Decoder:
    """Decodes cycles with wsprd; one work directory per band keeps wsprd's hash table (type 2/3 messages)."""

    def __init__(self, wsprd: Path, work_dir: Path, workers: int = 3):
        self.wsprd = wsprd
        self.work_dir = work_dir
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="wsprd")

    def decode_file(self, c2: Path, band: str, options: list[str], rx_locator: str | None) -> tuple[list[Spot], float]:
        band_dir = self.work_dir / band
        band_dir.mkdir(parents=True, exist_ok=True)
        all_wspr = band_dir / "ALL_WSPR.TXT"
        if all_wspr.exists() and all_wspr.stat().st_size > 1_000_000:
            all_wspr.unlink()
        start = all_wspr.stat().st_size if all_wspr.exists() else 0
        t0 = time.monotonic()
        try:
            subprocess.run([str(self.wsprd), *options, "-a", str(band_dir), str(c2)], cwd=band_dir,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=100, check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            log.warning("%s: wsprd failed on %s: %s", band, c2.name, exc)
            return [], time.monotonic() - t0
        elapsed = time.monotonic() - t0
        spots = []
        if all_wspr.exists():
            with open(all_wspr) as f:
                f.seek(start)
                for line in f:
                    spot = parse_all_wspr(line, rx_locator)
                    if spot:
                        spot.band = band
                        spots.append(spot)
        return spots, elapsed

    def decode_cycle(self, files: dict[str, Path], options: list[str], rx_locator: str | None, keep: bool):
        """files: band -> .c2 path. Returns {band: (spots, seconds)}; deletes the files unless keep."""
        futures = {band: self.pool.submit(self.decode_file, path, band, options, rx_locator)
                   for band, path in files.items()}
        results = {band: fut.result() for band, fut in futures.items()}
        if not keep:
            for path in files.values():
                try:
                    os.unlink(path)
                except OSError:
                    pass
        return results
