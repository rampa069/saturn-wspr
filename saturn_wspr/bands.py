"""Band plan: WSPR dial frequencies (USB dial, the WSPR sub-band is dial + 1400 .. 1600 Hz) and, for the wide
(192 kHz) capture, the DDC centre, the centre of the CW segment decoded (+-40 kHz around it) and the NCDXF beacon
frequency the receiver also covers."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Band:
    name: str
    dial_hz: int
    ddc_hz: int         # wide capture: DDC centre; WSPR (dial + 1500) within 80 kHz of it, in whole Hz
    cw_centre_hz: int   # wide capture: centre of the CW segment, within 46 kHz of ddc_hz
    ncdxf_hz: int = 0   # wide capture: NCDXF/IARU beacon frequency within 80 kHz of ddc_hz, 0 = none
    label: str = ""     # shown instead of the name

    @property
    def wspr(self) -> bool:
        return self.dial_hz != 0


# WSPR: WSJT-X defaults. 60 m: 5.3647 MHz is the WSPR frequency of the 5351.5-5366.5 kHz WRC-15 allocation (most of
# Europe); 5.2872 MHz is the older US channel. Both are offered; at most ten bands can run at once (one DDC each).
# CW: the IARU Region 1 CW segments (160 m 1800-1840, 80 m 3500-3570, 40 m 7000-7040, 30 m 10100-10130,
# 20 m 14000-14070, 17 m 18068-18095, 15 m 21000-21070, 12 m 24890-24915, 10 m 28000-28070 kHz) fit in the +-40 kHz
# decoded around cw_centre_hz; the DDC sits between that segment and the WSPR frequency.
# NCDXF beacons (14.100, 18.110, 21.150, 24.930, 28.200 MHz): inside the 20, 17, 15 and 12 m streams; 28.200 is out
# of reach of the 10 m one, so "10m-bcn" is a receiver of its own without WSPR: 28.165-28.245 MHz, where the 10 m
# beacons are, decoded by the CW skimmer (beacons sending VVV DE CALL/B) and with the NCDXF monitor on 28.200.
BANDS = [
    Band("160m", 1_836_600, 1_825_000, 1_820_000),
    Band("80m", 3_568_600, 3_545_000, 3_535_000),
    Band("60m", 5_364_700, 5_360_000, 5_360_000),
    Band("60m-us", 5_287_200, 5_320_000, 5_330_000),
    Band("40m", 7_038_600, 7_025_000, 7_020_000),
    Band("30m", 10_138_700, 10_120_000, 10_115_000),
    Band("20m", 14_095_600, 14_060_000, 14_035_000, 14_100_000),
    Band("17m", 18_104_600, 18_090_000, 18_081_000, 18_110_000),
    Band("15m", 21_094_600, 21_075_000, 21_035_000, 21_150_000),
    Band("12m", 24_924_600, 24_910_000, 24_905_000, 24_930_000),
    Band("10m", 28_124_600, 28_075_000, 28_035_000),
    Band("10m-bcn", 0, 28_190_000, 28_205_000, 28_200_000, "10m beacons"),
]
BY_NAME = {b.name: b for b in BANDS}
NCDXF_BANDS = [b.name for b in BANDS if b.ncdxf_hz]
DEFAULT_BANDS = ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m"]
MAX_BANDS = 10

# CW skimmer: one engine per band. Measured on a CM5 (4 cores) next to ten WSPR bands: eight CW bands run without
# dropping samples (the board then runs at about 75 C: give it a fan); ten fall behind at busy times.
DEFAULT_CW_BANDS = ["80m", "40m", "30m", "20m", "17m", "15m", "10m"]
MAX_CW_BANDS = 8


def band_of(freq_hz: float) -> str | None:
    """Band name of a WSPR spot frequency (within 1 kHz of a band's WSPR sub-band)."""
    for b in BANDS:
        if b.dial_hz + 400 <= freq_hz <= b.dial_hz + 2600:
            return b.name
    return None
