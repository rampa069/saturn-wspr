"""NCDXF/IARU International Beacon Project: who is on the air when, and what a slot's envelope says.

Eighteen beacons take turns on 14.100, 18.110, 21.150, 24.930 and 28.200 MHz in 10 s slots, a 3-minute cycle
locked to UTC: at the start of each cycle 4U1UN is on 14.100, and every 10 s each beacon steps one band up and the
next beacon in the list starts on 14.100. A transmission is the callsign at 22 WPM and four 1 s dashes, the callsign
and the first dash at 100 W, then 10 W, 1 W and 0.1 W (https://www.ncdxf.org/beacon/).
"""

import math
from dataclasses import dataclass

FREQS_HZ = [14_100_000, 18_110_000, 21_150_000, 24_930_000, 28_200_000]
SLOT_SECONDS = 10
CYCLE_SECONDS = 180
LEVELS_W = [100, 10, 1, 0.1]


@dataclass(frozen=True)
class Beacon:
    call: str
    place: str
    locator: str


# Slot order and grid squares from https://www.ncdxf.org/beacon/beaconlocations.html
BEACONS = [
    Beacon("4U1UN", "United Nations, New York", "FN30as"),
    Beacon("VE8AT", "Inuvik, Canada", "CP38gh"),
    Beacon("W6WX", "Mt. Umunhum, California", "CM97bd"),
    Beacon("KH6RS", "Maui, Hawaii", "BL10ts"),
    Beacon("ZL6B", "Masterton, New Zealand", "RE78tw"),
    Beacon("VK6RBP", "Rolystone, Australia", "OF87av"),
    Beacon("JA2IGY", "Mt. Asama, Japan", "PM84jk"),
    Beacon("RR9O", "Novosibirsk, Russia", "NO14kx"),
    Beacon("VR2B", "Hong Kong", "OL72bg"),
    Beacon("4S7B", "Colombo, Sri Lanka", "MJ96wv"),
    Beacon("ZS6DN", "Pretoria, South Africa", "KG33xi"),
    Beacon("5Z4B", "Kimathi, Kenya", "KI88kv"),
    Beacon("4X6TU", "Tel Aviv, Israel", "KM72jb"),
    Beacon("OH2B", "Lohja, Finland", "KP20eh"),
    Beacon("CS3B", "Madeira", "IM12jt"),
    Beacon("LU4AA", "Buenos Aires, Argentina", "GF05tj"),
    Beacon("OA4B", "Lima, Peru", "FH17mw"),
    Beacon("YV5B", "Caracas, Venezuela", "FK60nd"),
]


def beacon_at(freq_hz: int, t: float) -> Beacon:
    """The beacon transmitting on freq_hz in the slot that contains UTC time t."""
    slot = int(t % CYCLE_SECONDS) // SLOT_SECONDS
    return BEACONS[(slot - FREQS_HZ.index(freq_hz)) % len(BEACONS)]


MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....", "I": "..",
    "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....", "6": "-....", "7": "--...",
    "8": "---..", "9": "----.",
}
WPM = 22
UNIT_S = 1.2 / WPM


def call_seconds(call: str) -> float:
    """Keying time of a callsign at 22 WPM: dit 1 unit, dah 3, 1 between elements, 3 between letters."""
    units = 0
    for i, ch in enumerate(call):
        code = MORSE[ch]
        units += sum(1 if e == "." else 3 for e in code) + len(code) - 1 + (3 if i else 0)
    return units * UNIT_S


# The capture's envelope is 10 log10(x * SNR_K), x = (bin power - noise) / noise per 11.7 Hz bin (128-point Hann at
# 1500 Hz), SNR_K the step from there to a 2500 Hz noise bandwidth; values <= ENV_FLOOR mean x <= 0.
SNR_K = (3 * 128 / 8) / 64 ** 2 * 1500 / 2500
ENV_FLOOR = -40
# Measured on the air: dash k (0..3) is keyed from about call end + 0.25 + k s for 0.9 s. The window inside it
# leaves out the edges, which the 85 ms analysis frames smear.
DASH_START_S = 0.35
DASH_LEN_S = 0.7
DETECT_X = 1.5        # mean x over a dash above the quiet rest of the slot: noise alone gives 0 +- ~0.2
STEP_DB = 4           # each dash is 10 dB below the one before; a steady carrier is not
QUIET_START_S = 4.6   # after the call: the beacon is silent from the end of the fourth dash to the end of the slot
DETECT_DB = 10 * math.log10(DETECT_X * SNR_K)   # the detection threshold in dB (about -20)
# A 100 W dash this far above the threshold puts the 10 W dash at least 6 dB above it: when that one is missing, what
# was heard is a carrier or another station on the frequency, not the beacon. Measured: such one-dash hearings at
# -4 dB and above came in bursts on every beacon at once, up to +20 dB (2026-12-19).
SECOND_DASH_DB = DETECT_DB + 10 + 6


@dataclass
class Hearing:
    beacon: Beacon
    band: str
    time: int
    snr: int          # dB in 2500 Hz, the 100 W dash
    levels: int       # dashes heard, 1..4
    dash_db: list     # SNR of each dash heard


def analyse(slot: dict) -> Hearing | None:
    """Read one slot's envelope ({"band", "freq_hz", "t", "dt", "env"}) from the capture: the beacon on the air and
    how many of its dashes came through, or None if the 100 W dash did not."""
    beacon = beacon_at(slot["freq_hz"], slot["t"] + SLOT_SECONDS / 2)
    env, dt = slot["env"], slot["dt"]
    call_s = call_seconds(beacon.call)
    start = call_s + DASH_START_S

    def mean_x(a_s, b_s):
        xs = [0.0 if v <= ENV_FLOOR else 10 ** (v / 10) / SNR_K for v in env[int(a_s / dt):int(b_s / dt)]]
        return sum(xs) / len(xs) if xs else None

    quiet = mean_x(call_s + QUIET_START_S, SLOT_SECONDS - 0.2)   # noise, or a carrier that is not the beacon
    if quiet is None:
        return None
    levels = []
    for k in range(len(LEVELS_W)):
        x = mean_x(start + k, start + k + DASH_LEN_S)
        if x is None:
            break
        x -= quiet
        db = 10 * math.log10(x * SNR_K) if x > 0 else ENV_FLOOR
        if x < DETECT_X or (levels and db > levels[-1] - STEP_DB):
            break
        levels.append(db)
    if not levels or (len(levels) == 1 and levels[0] >= SECOND_DASH_DB):
        return None
    return Hearing(beacon, slot["band"], int(slot["t"]), round(levels[0]), len(levels), [round(v) for v in levels])
