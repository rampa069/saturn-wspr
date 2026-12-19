"""Receiver settings, kept in <home>/config.json and editable from the web front end."""

import ipaddress
import json
import re
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import bands, locator, rbn

_CALLSIGN = re.compile(r"^[A-Z0-9]{1,4}(/[A-Z0-9]{1,4})?[0-9][A-Z0-9]{0,4}[A-Z](/[A-Z0-9]{1,4})?$")


def valid_callsign(call: str) -> bool:
    """A plausible amateur callsign (with optional prefix/suffix), e.g. EA5ABC, K1ABC/P, EA8/DL1ABC."""
    return bool(_CALLSIGN.match(call or "")) and any(c.isdigit() for c in call)


PRIVATE_NETWORKS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7",
                    "fe80::/10")


def networks(cidrs: list[str]) -> list:
    return [ipaddress.ip_network(c, strict=False) for c in cidrs]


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
    # clients allowed to change the settings; requests through a Cloudflare tunnel (Cf-Connecting-Ip) never are
    admin_networks: list[str] = field(default_factory=lambda: list(PRIVATE_NETWORKS))
    keep_days: int = 90                # spots, cycles and beacon hearings older than this are deleted; 0 = keep all
    cw: bool = True                    # CW skimmer (192 kHz per band); off = WSPR only at 48 kHz
    cw_bands: list[str] = field(default_factory=lambda: list(bands.DEFAULT_CW_BANDS))
    cw_telnet_port: int = 0            # CW-Skimmer-style telnet feed (RBN Aggregator, loggers); 0 = off
    cw_update_dict: bool = True        # keep MASTER.SCP (known calls, better CW spots) and cty.dat (countries) a week fresh
    ncdxf: bool = True                 # NCDXF/IARU beacon monitor (needs the 192 kHz capture)
    rbn: str = "off"                   # Reverse Beacon Network uploads of the CW spots: off, test (no upload) or on
    rbn_name: str = ""                 # operator name, sent to the RBN
    rbn_qth: str = ""                  # QTH (town, country), sent to the RBN
    rbn_validation: str = "Normal"     # skimmer validation level reported to the RBN

    @property
    def wide(self) -> bool:
        """192 kHz capture: needed by the CW skimmer and the beacon monitor."""
        return bool(self.cw and self.cw_bands) or self.ncdxf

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
        known = [bands.BY_NAME[b] for b in self.bands if b in bands.BY_NAME]
        if known and not any(b.wspr for b in known):
            e.append("bands: at least one WSPR band")
        if not self.wide and any(not b.wspr for b in known):
            e.append("bands: the beacon receivers need the CW skimmer or the beacon monitor on")
        if any(b not in self.bands for b in self.cw_bands):
            e.append("cw_bands: only bands that are received")
        if len(self.cw_bands) > bands.MAX_CW_BANDS:
            e.append(f"cw_bands: at most {bands.MAX_CW_BANDS} (CPU)")
        if not isinstance(self.cw_telnet_port, int) or not (self.cw_telnet_port == 0
                                                             or 1024 <= self.cw_telnet_port <= 65535):
            e.append("cw_telnet_port: 0 (off) or 1024-65535")
        if self.rbn not in rbn.MODES:
            e.append("rbn: off, test or on")
        elif self.rbn != "off":
            if not (self.cw and self.cw_bands):
                e.append("rbn: needs the CW skimmer")
            if not self.cw_telnet_port:
                e.append("rbn: needs the telnet feed (it reads the spots from it)")
            if not self.can_upload:
                e.append("rbn: needs the callsign and locator")
        if self.rbn_validation not in rbn.VALIDATION_LEVELS:
            e.append(f"rbn_validation: {', '.join(rbn.VALIDATION_LEVELS)}")
        if len(self.rbn_name) > 40 or len(self.rbn_qth) > 60:
            e.append("rbn_name/rbn_qth: at most 40/60 characters")
        try:
            networks(self.admin_networks)
        except (TypeError, ValueError) as exc:
            e.append(f"admin_networks: {exc}")
        if not isinstance(self.keep_days, int) or isinstance(self.keep_days, bool) or self.keep_days < 0:
            e.append("keep_days: 0 (keep everything) or a number of days")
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
        c.rbn_name = (c.rbn_name or "").strip()
        c.rbn_qth = (c.rbn_qth or "").strip()
        # keep the frequency order of the band table
        c.bands = [b.name for b in bands.BANDS if b.name in c.bands] + [b for b in c.bands if b not in bands.BY_NAME]
        # CW runs only on received bands: a band taken out of the receiver leaves the CW list too
        c.cw_bands = [b for b in c.bands if b in c.cw_bands]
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
