# saturn-wspr

A WSPR receiver that listens to **all ten HF WSPR bands at once** on a Saturn-class SDR board (Artix-7 FPGA with ten
DDCs, PCIe/XDMA to a Raspberry Pi compute module). Every 2-minute cycle is decoded on all bands, and the spots go to
[wsprnet.org](https://wsprnet.org) and [PSK Reporter](https://pskreporter.info). A web page shows them live.

- one DDC per band: 160, 80, 60, 40, 30, 20, 17, 15, 12 and 10 m from a single antenna input
- decoding with `wsprd` from WSJT-X (included), deep search and OSD enabled
- spots stored in SQLite, with distance and bearing from your locator
- web front end in tabs (WSPR, CW, beacons, station): a map of the stations heard with the grey line and the
  great-circle path, filtered by band and time range (1 h to 7 days), per-band activity and noise level, the spot
  lists, settings (callsign, locator, input, bands, reporting). The map tiles come from OpenStreetMap, so the
  browser needs internet access for them
- uploads that fail stay queued and are retried
- **CW skimmer** on up to eight bands at the same time, from the same DDCs: CW stations calling CQ are spotted,
  shown on the page and, optionally, served on a CW-Skimmer-style telnet feed (port 7300) for a logger and uploaded
  to the Reverse Beacon Network; CW beacons ("VVV DE CALL/B") are spotted too, as BEACON
- **NCDXF/IARU beacon monitor**: the 18 beacons of the International Beacon Project on 14.100, 18.110, 21.150,
  24.930 and 28.200 MHz, with the SNR of each and how many of its four power steps (100 W to 0.1 W) came through, in a
  grid on the page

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
- **CW skimmer** (on by default): the DDCs run at 192 kHz instead, each centred between the band's CW segment and its
  WSPR frequency. A front stage brings WSPR down to 48 kHz for the chain above, and for each CW band a thread mixes
  the CW segment to the centre, decimates to 96 kHz (+-40 kHz decoded) and runs the engine of
  [skimmer-for-linux](https://github.com/OK1BR/skimmer-for-linux) (included without its TCI client and GTK app): a
  polyphase filter bank of 768 channels, a CW decoder per channel, callsign extraction and the RBN spot policy (only
  stations calling CQ, calls read more than once or known from MASTER.SCP, look-alike rules). A dedicated thread on
  CPU 0 does nothing but read samples, since ten 192 kHz streams fill the board's RX FIFO in about 8 ms; wsprd and
  the CW decoders run on the other CPUs, the decoders at lower priority, so WSPR never loses samples to CW.
- **NCDXF monitor**: the beacons take turns in 10 s slots on a fixed UTC schedule, so which one is on the air is known
  from the clock. `wspr-capture` brings +-750 Hz around each beacon frequency its streams cover down to 1500 Hz and
  prints the envelope of every slot; the service reads the four 1 s dashes from it at the times the callsign's length
  at 22 WPM fixes, and counts a dash only if it stands above the silent end of the slot and below the one before (so a
  steady carrier is not a beacon). A 100 W dash at -4 dB or more without the 10 W one is not taken either: the 10 W
  dash would have been well above the detection threshold, so what was heard is another signal on the frequency.
  28.200 MHz is out of reach of the 10 m WSPR stream: the band list offers
  **"10m beacons"**, a receiver without WSPR on 28.165-28.245 MHz (the 10 m beacon segment) for the NCDXF beacon and
  the CW skimmer.
- **`saturn_wspr`** (Python 3.11+, standard library only) supervises the capture, runs the decoder, stores the spots,
  uploads them and serves the web page.

## Requirements

- A Saturn-class board with the XDMA driver loaded and its user able to open `/dev/xdma0_*`.
- `libsaturn` 0.5 or later (development package, found with pkg-config).
- CMake, a C compiler, gfortran and FFTW (`libfftw3-dev`), Python 3.11 or later; for the CW skimmer also GLib
  (`libglib2.0-dev`). `-DSATURN_WSPR_BUILD_SKIMMER=OFF` builds without it.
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

python3 -m saturn_wspr --home ~/wspr-data --listen 0.0.0.0:8073 --log ~/wspr-data/saturn-wspr.log
```

Open `http://<board>:8073/`, then set your callsign and locator in **Settings**. Nothing is uploaded until both are
set. The service finds `wspr-capture` and `wsprd` in `build/`, in `libexec/saturn-wspr`, or with `--capture` and
`--wsprd`. With `--log` the log goes to a file rotated at 5 MB (four old files kept); without it, to standard
error (the journal, under systemd).

The receiver needs the board's RX stream for itself. Other programs that stream from the board (p2app, SoapySDR
applications) cannot run at the same time.

### As a service

`systemd/saturn-wspr.service` is a template: install the files, adjust `User`, `WorkingDirectory` and the data
directory, then `systemctl enable --now saturn-wspr`.

### On the internet (Cloudflare Tunnel)

The page can be published under your own domain through a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/),
with no port opened on the router. Seen through the tunnel it is **read-only**: the settings can only be changed from
the local network (`admin_networks`, the private address ranges by default), and a request that comes through
Cloudflare (it carries `Cf-Connecting-Ip`) never can, even though cloudflared connects from localhost.

With the domain on Cloudflare and [cloudflared](https://pkg.cloudflare.com/) installed on the board:

```
cloudflared tunnel login                          # once, in a browser: picks the domain
cloudflared tunnel create saturn-wspr             # writes ~/.cloudflared/<tunnel id>.json
cloudflared tunnel route dns saturn-wspr wspr.example.com
cp systemd/cloudflared-config.yml ~/.cloudflared/config.yml   # then set the tunnel id and the host name
cloudflared tunnel run saturn-wspr                # try it; as a service: systemd/saturn-wspr-tunnel.service
```

## Settings

Kept in `<home>/config.json` and editable from the web page:

| Setting | Meaning |
|---|---|
| `callsign`, `locator` | Receiver identity for the uploads (locator 4 or 6 characters) |
| `antenna` | Free text, sent to PSK Reporter |
| `input` | `adc1` or `adc2` |
| `bands` | Up to ten of `160m 80m 60m 60m-us 40m 30m 20m 17m 15m 12m 10m 10m-bcn`. `60m` is 5.3647 MHz (WRC-15 band); `60m-us` is 5.2872 MHz; `10m-bcn` is the 10 m beacon receiver (no WSPR) |
| `upload_wsprnet`, `upload_pskreporter` | Reporting on or off |
| `wsprd_options` | Decoder options, default `-C 500 -o 4 -d` |
| `cw` | CW skimmer on or off (off: WSPR only, DDCs at 48 kHz) |
| `cw_bands` | Up to eight of the received bands (CPU limit measured on a CM5), default 80, 40, 30, 20, 17, 15 and 10 m |
| `cw_telnet_port` | CW-Skimmer-style telnet feed of the CW spots, `0` = off (7300 is the usual port) |
| `ncdxf` | NCDXF/IARU beacon monitor on or off (needs the 192 kHz capture, like the CW skimmer) |
| `rbn` | Reverse Beacon Network uploads of the CW spots: `off`, `test` (nothing sent, see below) or `on` |
| `rbn_name`, `rbn_qth`, `rbn_validation` | Operator name, QTH and validation level (`Minimal`, `Normal`, `Aggressive`, `Paranoid`) sent to the RBN |
| `cw_update_dict` | Fetch MASTER.SCP from supercheckpartial.com (calls it knows are spotted sooner) and cty.dat from country-files.com (the country of each CW spot) when missing or a week old |
| `admin_networks` | Address ranges allowed to change the settings, default the private ones; never through a Cloudflare tunnel. Only in `config.json` |
| `keep_days` | Days of spots, cycles and beacon hearings kept in `spots.db`, default 90; older ones are deleted at start and once a day. `0` keeps everything. Only in `config.json` |

## Reporting

- **wsprnet**: after each cycle, the new spots are posted in one request to `meptspots.php`, in wsprd's
  `ALL_WSPR.TXT` format.
- **PSK Reporter**: IPFIX over UDP to `report.pskreporter.info:4739`, following the
  [developer notes](https://pskreporter.info/pskdev.html):
  - a send at most every five minutes, at times not aligned to the clock;
  - each station once per band in each send;
  - templates in the first three datagrams and then hourly.

### CW spots and the Reverse Beacon Network

The telnet feed speaks the CW Skimmer dialect (`DX de CALL-#: ...`, the same columns), which is what the
[RBN Aggregator](https://www.reversebeacon.net/pages/Aggregator+34) reads. The Aggregator is a Windows program, so
its upload side is built in (`saturn_wspr/rbn.py`, ported from Aggregator 6.7 in its "Combine Skimmers" mode):

- it reads the spots from the telnet feed (so `cw_telnet_port` must be on) and parses them as the Aggregator does;
- it identifies the node to the RBN (`id.php`) at start and every five minutes, with the callsign, locator, name,
  QTH, the CW band ranges, the validation level and a computer fingerprint (MD5 of the MAC addresses and disk serial
  numbers, as the Aggregator sends);
- it posts the spots (`s.php`) as the server's reply asks: only the frequency windows it wants, at its upload
  interval, within its 3-minute spot limit;
- it adds the NCDXF monitor's hearings as NCDXF spots (the beacons send no CQ, so the CW skimmer never spots them):
  only those of 2 dB or more in 500 Hz, the weakest NCDXF spots CW skimmers post, that include the 10 W dash.

`rbn` = `test` does all of that without connecting to the RBN: what would be sent is written to
`rbn-test.jsonl` in the data directory, with the server's rules assumed (every spot wanted, one post a minute).

## License

GPL-3.0-or-later. `third_party/wsprd` is from WSJT-X (Joe Taylor K1JT, Steven Franke K9AN and the WSJT Development
Group), GPL-3.0-or-later. `third_party/skimmer` is the engine of skimmer-for-linux (OK1BR), GPL-3.0-or-later, with
the WDSP subset it uses (Warren Pratt NR0V), GPL; see `third_party/skimmer/README.saturn-wspr`. `saturn_wspr/web/vendor/leaflet` is Leaflet 1.9.4
(BSD-2-Clause, see its `LICENSE`).
