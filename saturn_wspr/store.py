"""Spot store (SQLite)."""

import sqlite3
import threading
import time
from dataclasses import asdict, dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS spots (
    id INTEGER PRIMARY KEY,
    cycle INTEGER NOT NULL,          -- UTC start of the 2-minute cycle, Unix seconds
    band TEXT NOT NULL,
    freq_hz INTEGER NOT NULL,
    snr INTEGER NOT NULL,
    dt REAL NOT NULL,
    drift INTEGER NOT NULL,
    callsign TEXT NOT NULL,
    locator TEXT,
    dbm INTEGER,
    distance_km REAL,
    bearing REAL,
    line TEXT NOT NULL,               -- the ALL_WSPR.TXT line (wsprnet upload format)
    wsprnet INTEGER NOT NULL DEFAULT 0,      -- 0 pending, 1 uploaded, 2 not to be uploaded
    pskreporter INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS spots_cycle ON spots(cycle);
CREATE INDEX IF NOT EXISTS spots_wsprnet ON spots(wsprnet);
CREATE INDEX IF NOT EXISTS spots_pskreporter ON spots(pskreporter);
CREATE TABLE IF NOT EXISTS cycles (
    cycle INTEGER NOT NULL,
    band TEXT NOT NULL,
    rms_dbfs REAL,
    spots INTEGER NOT NULL DEFAULT 0,
    decode_seconds REAL,
    PRIMARY KEY (cycle, band)
);
"""


@dataclass
class Spot:
    cycle: int
    band: str
    freq_hz: int
    snr: int
    dt: float
    drift: int
    callsign: str
    locator: str | None
    dbm: int | None
    distance_km: float | None
    bearing: float | None
    line: str


class Store:
    def __init__(self, path):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def add_spots(self, spots: list[Spot], upload: bool):
        state = 0 if upload else 2
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO spots (cycle, band, freq_hz, snr, dt, drift, callsign, locator, dbm, distance_km, "
                "bearing, line, wsprnet, pskreporter) VALUES (:cycle, :band, :freq_hz, :snr, :dt, :drift, :callsign, "
                ":locator, :dbm, :distance_km, :bearing, :line, :up, :up)",
                [asdict(s) | {"up": state} for s in spots])

    def add_cycle(self, cycle: int, band: str, rms_dbfs: float | None = None, spots: int | None = None,
                  decode_seconds: float | None = None):
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO cycles (cycle, band) VALUES (?, ?)", (cycle, band))
            for col, val in (("rms_dbfs", rms_dbfs), ("spots", spots), ("decode_seconds", decode_seconds)):
                if val is not None:
                    self._db.execute(f"UPDATE cycles SET {col} = ? WHERE cycle = ? AND band = ?", (val, cycle, band))

    def pending(self, target: str, limit: int = 1000) -> list[sqlite3.Row]:
        assert target in ("wsprnet", "pskreporter")
        with self._lock:
            return self._db.execute(f"SELECT * FROM spots WHERE {target} = 0 ORDER BY cycle, id LIMIT ?",
                                    (limit,)).fetchall()

    def mark(self, target: str, ids: list[int], state: int = 1):
        assert target in ("wsprnet", "pskreporter")
        with self._lock, self._db:
            self._db.executemany(f"UPDATE spots SET {target} = ? WHERE id = ?", [(state, i) for i in ids])

    def spots(self, limit: int = 200, band: str | None = None, since: int | None = None) -> list[dict]:
        q, args = "SELECT * FROM spots WHERE 1=1", []
        if band:
            q += " AND band = ?"
            args.append(band)
        if since:
            q += " AND cycle >= ?"
            args.append(since)
        q += " ORDER BY cycle DESC, snr DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [{k: r[k] for k in r.keys() if k != "line"} for r in rows]

    def stats(self, now: float | None = None) -> dict:
        now = now or time.time()
        out = {}
        with self._lock:
            for name, since in (("hour", now - 3600), ("day", now - 86400)):
                rows = self._db.execute(
                    "SELECT band, COUNT(*) AS spots, COUNT(DISTINCT callsign) AS calls, MAX(distance_km) AS best_km "
                    "FROM spots WHERE cycle >= ? GROUP BY band", (since,)).fetchall()
                out[name] = {r["band"]: {"spots": r["spots"], "calls": r["calls"], "best_km": r["best_km"]}
                             for r in rows}
            rows = self._db.execute(
                "SELECT cycle, band, spots, rms_dbfs FROM cycles WHERE cycle >= ? ORDER BY cycle",
                (now - 6 * 3600,)).fetchall()
            out["cycles"] = [dict(r) for r in rows]
            best = self._db.execute(
                "SELECT callsign, locator, band, distance_km, snr, cycle FROM spots WHERE cycle >= ? "
                "AND distance_km IS NOT NULL ORDER BY distance_km DESC LIMIT 1", (now - 86400,)).fetchone()
            out["best_dx"] = dict(best) if best else None
            out["total"] = self._db.execute("SELECT COUNT(*) FROM spots").fetchone()[0]
        return out
