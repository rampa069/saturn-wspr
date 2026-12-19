"""DXCC entity of a callsign from cty.dat (AD1C's Country Files, https://www.country-files.com/).

A record is a header line, "Name: CQ: ITU: Continent: Lat: Lon: UTC offset: Primary prefix:", with the longitude
positive to the WEST, followed by its prefixes and exact calls ("=CALL") separated by commas and ended by ";". A
prefix or call may carry overrides, (CQ zone) [ITU zone] <lat/lon> {continent} ~UTC offset~, which only the zones
and continent of that entry change; they are read for the zones and ignored for the position (an entity is shown at
its own coordinates).
"""

import re
from dataclasses import dataclass

URL = "https://www.country-files.com/cty/cty.dat"


@dataclass(frozen=True)
class Entity:
    name: str
    prefix: str        # primary prefix, e.g. EA8
    cont: str
    cq: int
    itu: int
    lat: float
    lon: float         # degrees east


@dataclass(frozen=True)
class Match:
    entity: Entity
    cq: int
    itu: int
    cont: str


_OVERRIDE = re.compile(r"\((\d+)\)|\[(\d+)\]|<[^>]*>|\{(\w+)\}|~[^~]*~")
# suffixes that say how a station operates, not where it is
_OPERATING = {"P", "M", "A", "QRP", "QRPP", "LH", "LGT", "B", "R", "J", "AM", "MM", "BCN"}


class Cty:
    def __init__(self, text: str):
        self.prefixes: dict[str, Match] = {}
        self.calls: dict[str, Match] = {}
        self.entities: list[Entity] = []
        self.longest = 0
        for record in text.replace("\r", "").split(";"):
            record = record.strip()
            if not record:
                continue
            head, _, aliases = record.partition("\n")
            f = [x.strip() for x in head.split(":")]
            if len(f) < 8:
                continue
            prefix = f[7].lstrip("*")             # "*" marks entities only on the WAE / CQ lists
            ent = Entity(f[0], prefix, f[3], int(f[1]), int(f[2]), float(f[4]), -float(f[5]))
            self.entities.append(ent)
            for alias in aliases.replace("\n", " ").split(","):
                alias = alias.strip()
                if not alias:
                    continue
                cq, itu, cont = ent.cq, ent.itu, ent.cont
                for m in _OVERRIDE.finditer(alias):
                    if m.group(1):
                        cq = int(m.group(1))
                    elif m.group(2):
                        itu = int(m.group(2))
                    elif m.group(3):
                        cont = m.group(3)
                key = _OVERRIDE.sub("", alias).strip()
                match = Match(ent, cq, itu, cont)
                if key.startswith("="):
                    self.calls[key[1:]] = match
                else:
                    self.prefixes[key] = match
                    self.longest = max(self.longest, len(key))

    def _prefix(self, s: str) -> Match | None:
        for n in range(min(len(s), self.longest), 0, -1):
            m = self.prefixes.get(s[:n])
            if m:
                return m
        return None

    def lookup(self, call: str) -> Match | None:
        """The entity of a call, e.g. EA8/DL1ABC -> Canary Islands, K1ABC/P -> United States; None for /MM, /AM."""
        call = (call or "").upper().strip()
        if not call:
            return None
        if call in self.calls:
            return self.calls[call]
        parts = call.split("/")
        if len(parts) == 1:
            return self._prefix(call)
        if parts[-1] in ("MM", "AM"):                         # maritime and aeronautical mobile: no entity
            return None
        parts = [p for p in parts if p and p not in _OPERATING]
        if not parts:
            return None
        if len(parts) == 1:
            return self.calls.get(parts[0]) or self._prefix(parts[0])
        base, other = (parts[0], parts[1]) if len(parts[0]) >= len(parts[1]) else (parts[1], parts[0])
        if other.isdigit():                                 # K1ABC/4: a call area within the same entity
            return self.calls.get(base) or self._prefix(base)
        return self._prefix(other) or self._prefix(base)    # EA8/DL1ABC: where the station is
