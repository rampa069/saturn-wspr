"""WSPR dial frequencies (USB dial, the WSPR sub-band is dial + 1400 .. 1600 Hz)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Band:
    name: str
    dial_hz: int


# WSJT-X defaults. 60 m: 5.3647 MHz is the WSPR frequency of the 5351.5-5366.5 kHz WRC-15 allocation (most of
# Europe); 5.2872 MHz is the older US channel. Both are offered; at most ten bands can run at once (one DDC each).
BANDS = [
    Band("160m", 1_836_600),
    Band("80m", 3_568_600),
    Band("60m", 5_364_700),
    Band("60m-us", 5_287_200),
    Band("40m", 7_038_600),
    Band("30m", 10_138_700),
    Band("20m", 14_095_600),
    Band("17m", 18_104_600),
    Band("15m", 21_094_600),
    Band("12m", 24_924_600),
    Band("10m", 28_124_600),
]
BY_NAME = {b.name: b for b in BANDS}
DEFAULT_BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m"]
MAX_BANDS = 10


def band_of(freq_hz: float) -> str | None:
    """Band name of a spot frequency (within 1 kHz of a band's WSPR sub-band)."""
    for b in BANDS:
        if b.dial_hz + 400 <= freq_hz <= b.dial_hz + 2600:
            return b.name
    return None
