# saturn-wspr

A WSPR receiver that listens to **all ten HF WSPR bands at once** on a Saturn-class SDR board (Artix-7 FPGA with ten
DDCs, PCIe/XDMA to a Raspberry Pi compute module). Every 2-minute cycle is decoded on all bands, and the spots go to
[wsprnet.org](https://wsprnet.org) and [PSK Reporter](https://pskreporter.info). A web page shows them live.

- one DDC per band: 160, 80, 60, 40, 30, 20, 17, 15, 12 and 10 m from a single antenna input
- decoding with `wsprd` from WSJT-X (included), deep search and OSD enabled
- spots stored in SQLite, with distance and bearing from your locator
- web front end: live spot list, per-band activity and noise level, settings (callsign, locator, input, bands,
  reporting)
- uploads that fail stay queued and are retried

## How it works

```
antenna -> ADC -> 10 DDCs at 48 kHz --PCIe--> wspr-capture ---- .c2 files every 2 min ----> wsprd (per band)
                                              (fs/4 shift,                                     |
                                               FIR 48 kHz -> 375 Hz,                           v
                                               UTC alignment)                       saturn_wspr service
                                                                                   SQLite · web · uploads
```

- **`wspr-capture`** (C, [libsaturn](#requirements)) tunes each DDC 12 kHz below the WSPR sub-band, so the DDC's DC
  offset stays out of the passband. It shifts the band down by fs/4 (exact), decimates by 128 in two FIR stages with
  80 dB stop band, and writes one `YYMMDD_HHMM.c2` file per band and cycle, aligned to the even minute with the
  system clock (keep it NTP-synchronised).
- **`wsprd`**, WSJT-X 2.7.0 `lib/wsprd` unmodified, decodes each file. A cycle of ten bands takes a few seconds per
  band on a Raspberry Pi CM5.
- **`saturn_wspr`** (Python 3.11+, standard library only) supervises the capture, runs the decoder, stores the spots,
  uploads them and serves the web page.

## Requirements

- A Saturn-class board with the XDMA driver loaded and its user able to open `/dev/xdma0_*`.
- `libsaturn` 0.5 or later (development package, found with pkg-config).
- CMake, a C compiler, gfortran and FFTW (`libfftw3-dev`), Python 3.11 or later.
- An HF antenna on one RX input. Check the ADC is not overloaded. A 30 MHz low-pass filter helps if strong
  broadcast stations are nearby.
- An accurate reference (a 10 MHz GPSDO) makes the reported frequencies exact. Without one the decodes still work,
  but the spot frequencies carry the oscillator's error.

## Build and run

```
cmake -S . -B build -G Ninja
cmake --build build
ctest --test-dir build                         # DSP test
python3 -m unittest discover -s tests         # service tests

python3 -m saturn_wspr --home ~/wspr-data --listen 0.0.0.0:8073
```

Open `http://<board>:8073/`, then set your callsign and locator in **Settings**. Nothing is uploaded until both are
set. The service finds `wspr-capture` and `wsprd` in `build/`, in `libexec/saturn-wspr`, or with `--capture` and
`--wsprd`.

The receiver needs the board's RX stream for itself. Other programs that stream from the board (p2app, SoapySDR
applications) cannot run at the same time.

### As a service

`systemd/saturn-wspr.service` is a template: install the files, adjust `User`, `WorkingDirectory` and the data
directory, then `systemctl enable --now saturn-wspr`.

## Settings

Kept in `<home>/config.json` and editable from the web page:

| Setting | Meaning |
|---|---|
| `callsign`, `locator` | Receiver identity for the uploads (locator 4 or 6 characters) |
| `antenna` | Free text, sent to PSK Reporter |
| `input` | `adc1` or `adc2` |
| `bands` | Up to ten of `160m 80m 60m 60m-us 40m 30m 20m 17m 15m 12m 10m`. `60m` is 5.3647 MHz (WRC-15 band); `60m-us` is 5.2872 MHz |
| `upload_wsprnet`, `upload_pskreporter` | Reporting on or off |
| `wsprd_options` | Decoder options, default `-C 500 -o 4 -d` |

## Reporting

- **wsprnet**: after each cycle, the new spots are posted in one request to `meptspots.php`, in wsprd's
  `ALL_WSPR.TXT` format.
- **PSK Reporter**: IPFIX over UDP to `report.pskreporter.info:4739`, following the
  [developer notes](https://pskreporter.info/pskdev.html):
  - a send at most every five minutes, at times not aligned to the clock;
  - each station once per band in each send;
  - templates in the first three datagrams and then hourly.

## License

GPL-3.0-or-later. `third_party/wsprd` is from WSJT-X (Joe Taylor K1JT, Steven Franke K9AN and the WSJT Development
Group), GPL-3.0-or-later.
