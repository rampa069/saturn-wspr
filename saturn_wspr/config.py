"""Receiver settings, kept in <home>/config.json and editable from the web front end."""

import json
import re
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import bands, locator

_CALLSIGN = re.compile(r"^[A-Z0-9]{1,4}(/[A-Z0-9]{1,4})?[0-9][A-Z0-9]{0,4}[A-Z](/[A-Z0-9]{1,4})?$")


def valid_callsign(call: str) -> bool:
    """A plausible amateur callsign (with optional prefix/suffix), e.g. EA5ABC, K1ABC/P, EA8/DL1ABC."""
    return bool(_CALLSIGN.match(call or "")) and any(c.isdigit() for c in call)


@dataclass
class Config:
    callsign: str = ""                 # receiver callsign; no uploads while empty
    locator: str = ""                  # receiver locator, 4 or 6 characters
    antenna: str = ""                  # free text, sent to PSK Reporter
    input: str = "adc1"                # adc1 or adc2
    bands: list[str] = field(default_factory=lambda: list(bands.DEFAULT_BANDS))
    upload_wsprnet: bool = True
    upload_pskreporter: bool = True
    wsprd_options: list[str] = field(default_factory=lambda: ["-C", "500", "-o", "4", "-d"])
    device: str = ""                   # XDMA device prefix, empty = libsaturn default
    keep_c2: bool = False              # keep the .c2 files after decoding

    def errors(self) -> list[str]:
        e = []
        if self.callsign and not valid_callsign(self.callsign):
            e.append("callsign: not a valid callsign")
        if self.locator and not locator.valid(self.locator):
            e.append("locator: 4 or 6 characters, e.g. JN11 or JN11ab")
        if self.input not in ("adc1", "adc2"):
            e.append("input: adc1 or adc2")
        unknown = [b for b in self.bands if b not in bands.BY_NAME]
        if unknown:
            e.append(f"bands: unknown {', '.join(unknown)}")
        if len(self.bands) > bands.MAX_BANDS:
            e.append(f"bands: at most {bands.MAX_BANDS} (one DDC each)")
        if len(set(self.bands)) != len(self.bands):
            e.append("bands: listed twice")
        if len(self.antenna) > 64:
            e.append("antenna: at most 64 characters")
        return e

    @property
    def can_upload(self) -> bool:
        return valid_callsign(self.callsign) and locator.valid(self.locator)


class Settings:
    """Thread-safe holder of the current Config, persisted as JSON."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._listeners = []
        self._config = self._load()

    def _load(self) -> Config:
        if not self.path.exists():
            return Config()
        data = json.loads(self.path.read_text())
        known = {f.name for f in fields(Config)}
        return self._clean(Config(**{k: v for k, v in data.items() if k in known}))

    @staticmethod
    def _clean(c: Config) -> Config:
        c.callsign = (c.callsign or "").strip().upper()
        c.locator = locator.normalise((c.locator or "").strip()) if c.locator else ""
        c.antenna = (c.antenna or "").strip()
        # keep the frequency order of the band table
        c.bands = [b.name for b in bands.BANDS if b.name in c.bands] + [b for b in c.bands if b not in bands.BY_NAME]
        return c

    def get(self) -> Config:
        with self._lock:
            return Config(**asdict(self._config))

    def on_change(self, callback):
        self._listeners.append(callback)

    def update(self, changes: dict) -> tuple[Config | None, list[str]]:
        """Apply changes (a subset of the Config fields); returns (new config, []) or (None, errors)."""
        with self._lock:
            data = asdict(self._config)
        known = {f.name for f in fields(Config)}
        bad = [k for k in changes if k not in known]
        if bad:
            return None, [f"unknown setting {k}" for k in bad]
        data.update(changes)
        try:
            new = self._clean(Config(**data))
        except (TypeError, AttributeError) as exc:
            return None, [str(exc)]
        errors = new.errors()
        if errors:
            return None, errors
        with self._lock:
            old, self._config = self._config, new
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(new), indent=2) + "\n")
            tmp.replace(self.path)
        for cb in self._listeners:
            cb(old, new)
        return new, []
