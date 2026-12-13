"""Maidenhead locators: validation, centre coordinates, distance and bearing."""

import math
import re

_LOCATOR = re.compile(r"^[A-R]{2}[0-9]{2}([A-X]{2})?$", re.IGNORECASE)
EARTH_RADIUS_KM = 6371.0


def valid(locator: str) -> bool:
    return bool(_LOCATOR.match(locator or ""))


def normalise(locator: str) -> str:
    """'in80DO' -> 'IN80do' (field and square upper case, subsquare lower case)."""
    return locator[:4].upper() + locator[4:6].lower()


def to_latlon(locator: str) -> tuple[float, float]:
    """Centre of the square or subsquare, degrees (lat, lon)."""
    if not valid(locator):
        raise ValueError(f"bad locator {locator!r}")
    loc = locator.upper()
    lon = (ord(loc[0]) - 65) * 20 - 180 + int(loc[2]) * 2
    lat = (ord(loc[1]) - 65) * 10 - 90 + int(loc[3])
    if len(loc) == 6:
        lon += (ord(loc[4]) - 65) * 5 / 60 + 2.5 / 60
        lat += (ord(loc[5]) - 65) * 2.5 / 60 + 1.25 / 60
    else:
        lon += 1
        lat += 0.5
    return lat, lon


def distance_bearing(a: str, b: str) -> tuple[float, float]:
    """Great-circle distance (km) and initial bearing (degrees) from locator a to locator b."""
    lat1, lon1 = map(math.radians, to_latlon(a))
    lat2, lon2 = map(math.radians, to_latlon(b))
    dlon = lon2 - lon1
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    dist = 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return dist, (math.degrees(math.atan2(y, x)) + 360) % 360
