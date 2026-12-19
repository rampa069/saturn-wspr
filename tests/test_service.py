import struct
import tempfile
import time
import unittest
from pathlib import Path

from saturn_wspr import config, decoder, locator, rbn, uploaders
from saturn_wspr.store import Store

LINE = "261213 1258  -9  0.10  14.0970150  G8MCD IO91 23           1  0.47  1  1    0  0   8     1   612\n"
HASHED = "261213 1258 -28  0.20   7.0400510  <...> JM19IN 23        0  0.20  1  1    0  1  45   402   601\n"
TYPE2 = "261213 1300 -20  0.10  14.0970300  PJ4/K1ABC 33          0  0.30  1  1    0  0   8     1   612\n"


class ParseTests(unittest.TestCase):
    def test_normal_spot(self):
        s = decoder.parse_all_wspr(LINE, "IN80do")
        self.assertEqual((s.callsign, s.locator, s.dbm, s.snr, s.drift), ("G8MCD", "IO91", 23, -9, 1))
        self.assertEqual(s.freq_hz, 14_097_015)
        self.assertEqual(s.band, "20m")
        self.assertEqual(s.cycle, 1797166680)          # 2026-12-13 12:58 UTC
        self.assertAlmostEqual(s.distance_km, 1229, delta=5)   # IN80do (Madrid) -> IO91
        self.assertEqual(s.line, LINE.rstrip("\n"))

    def test_hashed_and_type2(self):
        self.assertIsNone(decoder.parse_all_wspr(HASHED, "IN80do"))   # unresolved hash: no callsign, not stored
        s = decoder.parse_all_wspr(TYPE2, "IN80do")
        self.assertEqual((s.callsign, s.locator, s.dbm), ("PJ4/K1ABC", None, 33))

    def test_cycle_of(self):
        self.assertEqual(decoder.cycle_of("261213_1258.c2"), 1797166680)
        self.assertIsNone(decoder.cycle_of("x.c2"))


class LocatorTests(unittest.TestCase):
    def test_validation(self):
        for good in ("IN80", "IN80do", "jn11AB"):
            self.assertTrue(locator.valid(good))
        for bad in ("", "IN8", "ZZ00", "IN80d", "IN80dz"):
            self.assertFalse(locator.valid(bad))
        self.assertEqual(locator.normalise("in80DO"), "IN80do")

    def test_distance(self):
        d, az = locator.distance_bearing("IN80do", "IN80do")
        self.assertLess(d, 0.01)
        d, az = locator.distance_bearing("JN58", "FN42")   # Munich area -> Boston area, ~6100 km, heading WNW
        self.assertAlmostEqual(d, 6100, delta=250)
        self.assertTrue(280 < az < 310)


class ConfigTests(unittest.TestCase):
    def test_callsigns(self):
        for good in ("EA1ABC", "K1ABC", "EA8/DL1ABC", "G8MCD/P", "2E0ABC"):
            self.assertTrue(config.valid_callsign(good), good)
        for bad in ("", "ABC", "EA5", "EA1ABC!"):
            self.assertFalse(config.valid_callsign(bad), bad)

    def test_update_validates_and_persists(self):
        with tempfile.TemporaryDirectory() as d:
            s = config.Settings(Path(d) / "config.json")
            self.assertFalse(s.get().can_upload)
            new, err = s.update({"callsign": "ea1abc", "locator": "in80do"})
            self.assertEqual(err, [])
            self.assertEqual((new.callsign, new.locator), ("EA1ABC", "IN80do"))
            self.assertTrue(new.can_upload)
            new, err = s.update({"bands": ["20m", "40m", "20m"]})
            self.assertEqual((new.bands, err), (["40m", "20m"], []))   # de-duplicated, in frequency order
            _, err = s.update({"bands": [b.name for b in config.bands.BANDS]})   # eleven: one too many
            self.assertTrue(err)
            _, err = s.update({"nonsense": 1})
            self.assertTrue(err)
            self.assertEqual(s.get().keep_days, 90)
            _, err = s.update({"keep_days": -1})
            self.assertTrue(err)
            self.assertEqual(config.Settings(Path(d) / "config.json").get().callsign, "EA1ABC")


class IpfixTests(unittest.TestCase):
    def test_datagram_layout(self):
        rec = uploaders.spot_record("G8MCD", 14_097_015, -9, "IO91", 1797166680)
        d = uploaders.build_datagram(5, 0x12345678, "EA1ABC", "IN80do", "", [rec], with_templates=True, now=1797166800)
        version, length, export, seq, domain = struct.unpack("!HHIII", d[:16])
        self.assertEqual((version, length, export, seq, domain), (10, len(d), 1797166800, 5, 0x12345678))
        pos, sets = 16, []
        while pos < len(d):
            sid, slen = struct.unpack("!HH", d[pos:pos + 4])
            self.assertEqual(slen % 4, 0)
            sets.append(sid)
            pos += slen
        self.assertEqual(pos, len(d))
        self.assertEqual(sets, [3, 2, 0x50E2, 0x50E3])
        # sender record as in the PSK Reporter examples: length-prefixed call, 4-byte frequency
        self.assertIn(b"\x05G8MCD" + struct.pack("!I", 14_097_015) + struct.pack("!b", -9) + b"\x04WSPR\x04IO91\x01", d)
        # the options template: 4 enterprise fields of 30351, scope count 1
        self.assertEqual(uploaders.RX_TEMPLATE_SET[4:10], struct.pack("!HHH", 0x50E2, 4, 1))
        self.assertEqual(uploaders.RX_TEMPLATE_SET[10:18], bytes.fromhex("8002FFFF0000768F"))

    def test_without_templates(self):
        d = uploaders.build_datagram(0, 0, "EA1ABC", "IN80do", "dipole", [], with_templates=False, now=0)
        self.assertEqual(struct.unpack("!H", d[16:18])[0], 0x50E2)


class StoreTests(unittest.TestCase):
    def test_pending_and_stats(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            s = decoder.parse_all_wspr(LINE, "IN80do")
            st.add_spots([s], upload=True)
            st.add_cycle(s.cycle, "20m", rms_dbfs=-110, spots=1)
            self.assertEqual(len(st.pending("wsprnet")), 1)
            st.mark("wsprnet", [st.pending("wsprnet")[0]["id"]])
            self.assertEqual(st.pending("wsprnet"), [])
            self.assertEqual(len(st.pending("pskreporter")), 1)
            stats = st.stats(now=s.cycle + 60)
            self.assertEqual(stats["hour"]["20m"]["spots"], 1)
            self.assertEqual(stats["best_dx"]["callsign"], "G8MCD")

    def test_stations(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            a = decoder.parse_all_wspr(LINE, "IN80do")
            b = decoder.parse_all_wspr(LINE.replace("  -9 ", " -20 ").replace("14.0970150", " 7.0400150"), "IN80do")
            b.band = "40m"
            st.add_spots([a, b], upload=False)
            rows = st.stations(0)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["callsign"], rows[0]["spots"], rows[0]["best_snr"]), ("G8MCD", 2, -9))
            self.assertEqual(sorted(rows[0]["bands"].split(",")), ["20m", "40m"])
            self.assertEqual(st.stations(0, "40m")[0]["best_snr"], -20)
            self.assertEqual(st.stations(a.cycle + 1), [])

    def test_ncdxf_hearings(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            st.add_ncdxf(1000, "20m", "CS3B", -10, 2)
            st.add_ncdxf(1180, "20m", "OH2B", -4, 3)
            st.add_ncdxf(1190, "17m", "CS3B", -12, 1)
            self.assertEqual(st.ncdxf_hearings(1100), [(1180, "20m", "OH2B", -4, 3), (1190, "17m", "CS3B", -12, 1)])
            self.assertEqual(st.ncdxf_hearings(0, "17m"), [(1190, "17m", "CS3B", -12, 1)])

    def test_prune(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            s = decoder.parse_all_wspr(LINE, "IN80do")
            st.add_spots([s], upload=True)
            st.add_cycle(s.cycle, "20m", spots=1)
            st.add_cw_spot({"time": s.cycle + 30, "band": "20m", "freq_hz": 14025000, "call": "K1ABC"})
            st.add_ncdxf(s.cycle + 30, "20m", "CS3B", -10, 2)
            self.assertEqual(st.prune(s.cycle), {"spots": 0, "cycles": 0, "cw_spots": 0, "ncdxf": 0})
            self.assertEqual(st.prune(s.cycle + 1), {"spots": 1, "cycles": 1, "cw_spots": 0, "ncdxf": 0})
            self.assertEqual(st.prune(s.cycle + 31), {"spots": 0, "cycles": 0, "cw_spots": 1, "ncdxf": 1})



class CwTests(unittest.TestCase):
    def test_band_plan_fits_the_wide_capture(self):
        from saturn_wspr import bands
        for b in bands.BANDS:
            if b.wspr:
                self.assertLessEqual(abs(b.dial_hz + 1500 - b.ddc_hz), 80_000, b.name)   # wspr_front_init limit
            if b.ncdxf_hz:
                self.assertLessEqual(abs(b.ncdxf_hz - b.ddc_hz), 0.42 * 192_000, b.name)   # ncdxf_init limit
            self.assertLessEqual(abs(b.cw_centre_hz - b.ddc_hz) + 40_000, 192_000 * 0.45, b.name)   # cw.c limit

    def test_cw_settings(self):
        with tempfile.TemporaryDirectory() as d:
            s = config.Settings(Path(d) / "config.json")
            new, errors = s.update({"bands": ["160m", "80m", "60m", "40m", "30m", "20m", "17m", "15m", "12m", "10m"],
                                    "cw_bands": ["160m", "80m", "40m", "30m", "20m", "17m", "15m", "12m", "10m"]})
            self.assertIsNone(new)
            self.assertTrue(any("at most" in e for e in errors))
            new, errors = s.update({"cw_telnet_port": 80})
            self.assertIsNone(new)
            new, errors = s.update({"bands": ["40m", "20m"], "cw_telnet_port": 7300})
            self.assertEqual(errors, [])
            self.assertEqual(new.cw_bands, ["40m", "20m"])     # CW follows the received bands

    def test_capture_args(self):
        from saturn_wspr.service import Receiver
        with tempfile.TemporaryDirectory() as d:
            r = Receiver(Path(d), Path("/bin/true"), Path("/bin/true"))
            cfg = r.settings.get()
            cfg.bands, cfg.cw_bands, cfg.cw_telnet_port, cfg.callsign = ["40m", "60m"], ["40m"], 7300, "EA1ABC"
            args = r._capture_args(cfg)
            self.assertIn("192000", args)
            self.assertEqual(args[-2:], ["40m:7038600:7025000:7020000", "60m:5364700:5360000:0"])
            self.assertEqual(args[args.index("-T") + 1:args.index("-T") + 4], ["7300", "-s", "EA1ABC"])
            cfg.cw = False
            self.assertEqual(r._capture_args(cfg)[-2:], ["40m:7038600:7025000:0", "60m:5364700:5360000:0"])
            cfg.bands = ["20m", "10m-bcn"]
            self.assertEqual(r._capture_args(cfg)[-2:], ["20m:14095600:14060000:0:14100000",
                                                         "10m-bcn:0:28190000:0:28200000"])
            cfg.ncdxf = False
            self.assertEqual(r._capture_args(cfg)[-1:], ["20m:14095600"])         # 48 kHz, WSPR only
            self.assertTrue(any("beacon receivers" in e for e in cfg.errors()))

    def test_cw_store(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            st.add_cw_spot({"band": "30m", "call": "CU8MD", "mode": "CW", "freq_hz": 10114031, "snr": 7, "wpm": 30,
                            "time": 1797293571})
            self.assertEqual(st.cw_spots()[0]["callsign"], "CU8MD")
            self.assertEqual(st.cw_stats(now=1797293600)["hour"]["30m"]["spots"], 1)


class NcdxfTests(unittest.TestCase):
    def test_schedule(self):
        from saturn_wspr import ncdxf
        t0 = 1797327000                                   # a multiple of 180 s: start of a beacon cycle
        self.assertEqual(ncdxf.beacon_at(14_100_000, t0 + 5).call, "4U1UN")
        self.assertEqual(ncdxf.beacon_at(18_110_000, t0 + 15).call, "4U1UN")   # one band up 10 s later
        self.assertEqual(ncdxf.beacon_at(14_100_000, t0 + 15).call, "VE8AT")
        self.assertEqual(ncdxf.beacon_at(28_200_000, t0 + 5).call, "CS3B")   # 4U1UN reaches it at 0:40
        self.assertEqual(ncdxf.beacon_at(18_110_000, t0 + 5).call, "YV5B")
        self.assertAlmostEqual(ncdxf.call_seconds("OH2B"), 51 * 1.2 / 22)

    def _slot(self, call, dash_db, carrier_db=None):
        from saturn_wspr import ncdxf
        dt, n = 0.02, 496
        env = [ncdxf.ENV_FLOOR] * n
        if carrier_db is not None:
            env = [carrier_db] * n
        start = ncdxf.call_seconds(call) + 0.25
        for k, db in enumerate(dash_db):
            for i in range(int((start + k) / dt), int((start + k + 0.9) / dt)):
                env[i] = db
        t = 1797327000 + 10 * ncdxf.BEACONS.index(ncdxf.BEACONS[[b.call for b in ncdxf.BEACONS].index(call)])
        return {"band": "20m", "freq_hz": 14_100_000, "t": t, "dt": dt, "env": env}

    def test_dashes(self):
        from saturn_wspr import ncdxf
        h = ncdxf.analyse(self._slot("OH2B", [5, -5, -15]))
        self.assertEqual((h.beacon.call, h.snr, h.levels), ("OH2B", 5, 3))
        self.assertIsNone(ncdxf.analyse(self._slot("OH2B", [])))
        self.assertIsNone(ncdxf.analyse(self._slot("OH2B", [], carrier_db=0)))   # a steady carrier is no beacon
        self.assertIsNone(ncdxf.analyse(self._slot("CS3B", [0, 0, 0, 0])))   # dashes must step down
        self.assertEqual(ncdxf.analyse(self._slot("CS3B", [-8, -8])).levels, 1)   # weak: the 10 W dash is lost
        # strong 100 W dash without the 10 W one: not the beacon
        self.assertIsNone(ncdxf.analyse(self._slot("CS3B", [10])))
        self.assertIsNone(ncdxf.analyse(self._slot("CS3B", [-3])))
        self.assertEqual(ncdxf.analyse(self._slot("CS3B", [-5])).levels, 1)
        self.assertAlmostEqual(ncdxf.SECOND_DASH_DB, -3.8, places=1)


CTY = """Spain:                    14:  37:  EU:   40.32:     3.43:    -1.0:  EA:
    AM,AN,AO,EA,EB,EC,ED,EE,EF,EG,EH,=EA9HU;
Canary Islands:           33:  36:  AF:   28.32:    15.85:     0.0:  EA8:
    AM8,AN8,AO8,EA8,EB8,EC8,ED8,EE8,EF8,EG8,EH8;
Fed. Rep. of Germany:     14:  28:  EU:   51.00:   -10.00:    -1.0:  DL:
    DA,DB,DC,DD,DF,DG,DH,DJ,DK,DL,DM,DN,DO,DP,DQ,DR;
United States:            05:  08:  NA:   37.60:    91.87:     5.0:  K:
    AA,K,N,W,W6(3)[6],=K1ABC/7;
"""


class CtyTests(unittest.TestCase):
    def test_lookup(self):
        from saturn_wspr import cty
        c = cty.Cty(CTY.replace("\n", "\r\n"))
        name = lambda call: c.lookup(call) and c.lookup(call).entity.name
        self.assertEqual(name("EA5ABC"), "Spain")
        self.assertEqual(name("EA8ABC"), "Canary Islands")                  # longest prefix
        self.assertEqual(name("EA8/DL1ABC"), "Canary Islands")              # where the station is
        self.assertEqual(name("DL1ABC/EA8"), "Canary Islands")
        self.assertEqual(name("DL1ABC/P"), "Fed. Rep. of Germany")
        self.assertEqual(name("K1ABC/4"), "United States")                  # a call area, same entity
        self.assertEqual(name("EA9HU"), "Spain")                            # exact call
        self.assertIsNone(c.lookup("K1ABC/MM"))
        self.assertIsNone(c.lookup("ZZ1ZZ"))
        w6 = c.lookup("W6XYZ")
        self.assertEqual((w6.cq, w6.itu, w6.entity.cq), (3, 6, 5))           # zone overrides
        self.assertEqual((w6.entity.lat, w6.entity.lon), (37.6, -91.87))    # longitude east-positive

    def test_cw_stations(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "s.db")
            for t, band, call, snr in ((100, "20m", "K1ABC", 10), (200, "40m", "K1ABC", 20), (300, "20m", "DL1X", 5)):
                st.add_cw_spot({"time": t, "band": band, "freq_hz": 14025000, "call": call, "snr": snr})
            rows = {r["callsign"]: r for r in st.cw_stations(0)}
            self.assertEqual((rows["K1ABC"]["spots"], rows["K1ABC"]["best_snr"], rows["K1ABC"]["last"]), (2, 20, 200))
            self.assertEqual(sorted(rows["K1ABC"]["bands"].split(",")), ["20m", "40m"])
            self.assertEqual([r["callsign"] for r in st.cw_stations(0, "40m")], ["K1ABC"])
            self.assertEqual(st.cw_first_heard(150, 400), {"K1ABC": 200, "DL1X": 300})
            self.assertEqual(st.cw_oldest(), 100)


class WebTests(unittest.TestCase):
    def test_settings_read_only_through_the_tunnel(self):
        import json
        import threading
        import urllib.error
        import urllib.request
        from saturn_wspr import web

        with tempfile.TemporaryDirectory() as d:
            class Receiver:
                settings = config.Settings(Path(d) / "config.json")

            server = web.serve(Receiver(), "127.0.0.1", 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}/api/config"

            def post(body, headers=None):
                req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                                              **(headers or {})})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code

            try:
                self.assertEqual(post({"antenna": "dipole"}), 200)                        # local network
                self.assertEqual(post({"antenna": "x"}, {"Cf-Connecting-Ip": "203.0.113.5"}), 403)   # tunnel
                self.assertEqual(Receiver.settings.get().antenna, "dipole")
                self.assertEqual(post({"admin_networks": ["10.0.0.0/8"]}), 200)
                self.assertEqual(post({"antenna": "x"}), 403)                             # 127.0.0.1 not listed
                self.assertTrue(Receiver.settings.update({"admin_networks": ["nonsense"]})[1])
            finally:
                server.shutdown()
                server.server_close()


class RbnTests(unittest.TestCase):
    # spot lines as our telnet feed writes them (the CW Skimmer layout)
    CQ = "DX de N0CALL-#:  14020.0  K1ABC         18 dB  24 WPM  CQ          1246Z"
    CQ40 = "DX de N0CALL-#:   7020.0  K1ABC         18 dB  24 WPM  CQ          1246Z"
    BCN = "DX de N0CALL-#:  28170.4  K1ABC/B       20 dB  15 WPM  BEACON      1243Z"
    NCDXF = "DX de N0CALL-#:  14100.0  4U1UN         12 dB  22 WPM  CQ          1250Z"

    def cfg(self, **kw):
        c = config.Config(callsign="N0CALL", locator="JN11ab", cw_telnet_port=7300, rbn="on", rbn_name="Op",
                          rbn_qth="Town", cw_bands=["80m", "40m", "10m", "10m-bcn"],
                          bands=["80m", "40m", "20m", "10m", "10m-bcn"])
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_parse_spot(self):
        s = rbn.parse_spot(self.CQ)
        self.assertEqual((s.freq, s.khz, s.call, s.snr, s.speed, s.mode, s.cq), ("14020.0", 14020.0, "K1ABC", "18",
                                                                                 "24", "CW", True))
        self.assertEqual(rbn.spot_element(s, rbn.spot_type(s, {})), ["14020.0", "K1ABC", "1", "18", "24", "0", "1",
                                                                      "", "D:"])
        self.assertEqual(rbn.parse_spot(self.CQ40).freq, "7020.0")
        b = rbn.parse_spot(self.BCN)
        self.assertEqual((b.cq, rbn.spot_type(b, {})), (False, "4"))
        self.assertEqual(rbn.spot_type(b, {"K1ABC/B28": 28170.0}), "3")     # in the server's beacon list
        self.assertEqual(rbn.spot_type(rbn.parse_spot(self.NCDXF), {}), "5")
        self.assertIsNone(rbn.parse_spot(self.CQ[:70]))                     # too short
        self.assertIsNone(rbn.parse_spot("SETT: vlNormal CQ 7000.0-7125.0"))

    def test_ncdxf_spot(self):
        # the line built for a beacon hearing has the feed's layout and is read back as an NCDXF spot (type 5)
        self.assertEqual(rbn.feed_line("N0CALL", 14020.0, "K1ABC", 18, 24, "CQ", 1797352000),
                         self.CQ.replace("1246Z", time.strftime("%H%MZ", time.gmtime(1797352000))))
        line = rbn.feed_line("N0CALL", 18110.0, "CS3B", -3 + rbn.SNR_2500_TO_500, 22, "NCDXF B", 1797352000)
        s = rbn.parse_spot(line)
        self.assertEqual((s.freq, s.call, s.snr, s.speed, s.cq), ("18110.0", "CS3B", "4", "22", False))
        self.assertEqual(rbn.spot_type(s, {}), "5")

        class Settings:
            def get(self):
                return config.Config(callsign="N0CALL", rbn="on")

        with tempfile.TemporaryDirectory() as d:
            up = rbn.RbnUploader(Path(d), Settings())
            up.ncdxf_spot("CS3B", 18_110_012, -6, 2, 1797352000)     # 1 dB in 500 Hz: too weak to post
            up.ncdxf_spot("CS3B", 18_110_012, -5, 1, 1797352000)     # 100 W dash only: maybe not the beacon
            up.ncdxf_spot("CS3B", 18_110_012, -5, 2, 1797352000)     # 2 dB, 10 W dash heard
            self.assertEqual(up.injected.qsize(), 1)
            self.assertIn("18110.0  CS3B ", up.injected.get_nowait())

    def test_windows(self):
        s = rbn.parse_spot(self.CQ)
        cq_only = [rbn.Window(14000, 14070, True, False, False, "CW")]
        self.assertTrue(rbn.wanted(cq_only, s, False))
        self.assertFalse(rbn.wanted(cq_only, rbn.parse_spot(self.CQ40), False))           # outside
        self.assertFalse(rbn.wanted([rbn.Window(0, 30000, True, False, False, "RTTY")], s, False))
        self.assertTrue(rbn.wanted([rbn.Window(0, 30000, False, True, False, "ALL")], s, False))

    def test_id_message(self):
        m = rbn.id_message(self.cfg(), "fp", False, 0)
        self.assertEqual(m["bandLimits"], "3500.0-3600.0,7000.0-7125.0,28000.0-28300.0")
        self.assertEqual(m["mIXEDBandLimits"], "3500.0-3600.0,7000.0-7125.0,28000.0-28300.")
        self.assertEqual(m["skimSignIn"], "Skimmer Server v.saturn wspr 0.1.0 is operated by Op, N0CALL")
        self.assertEqual(m["shortHash"], rbn.md5_hex("hello" + m["skimSignIn"] + "world")[:8])
        self.assertEqual((m["t"], m["aggVersion"], m["SkimPort"], m["skimGrid"]), ("id", "6.7", "7300", "JN11ab"))
        self.assertEqual(rbn.to_json({"b": "x/y", "A": 1}), '{"A":1,"b":"x\\/y"}')

    def test_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name, mac, physical in (("eth0", "d8:3a:dd:00:00:01", True), ("lo", "00:00:00:00:00:00", False),
                                        ("docker0", "02:42:00:00:00:02", False)):
                (root / "class/net" / name).mkdir(parents=True)
                (root / "class/net" / name / "address").write_text(mac + "\n")
                if physical:
                    (root / "class/net" / name / "device").mkdir()
            disk = root / "block/mmcblk0"
            (disk / "device").mkdir(parents=True)
            (disk / "removable").write_text("0\n")
            (disk / "device/serial").write_text("0x1234abcd\n")
            self.assertEqual(rbn.fingerprint(root), rbn.md5_hex("0x1234abcdD83ADD000001"))
            self.assertEqual(rbn.fingerprint(root / "none"), "No data for computer fingerprint.")

    def test_upload(self):
        """Whole path: telnet feed -> id message -> rules from the reply -> spots posted, and the 3-minute limit."""
        import http.server
        import json
        import socket
        import threading
        import time

        posts = []
        reply = {"serverUploadInterval": 0, "Limit3Min": 3, "nodeId": "42", "serverEpoch": int(time.time()),
                 "serverMessages": ["hello"],
                 "spotSettings": [{"startFreq": 1800, "endFreq": 30000, "cq": True, "de": False, "bcn": True,
                                   "modes": "CW"}]}

        class Rbn(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                posts.append((self.path, json.loads(body), body))
                out = json.dumps(reply).encode() if self.path.endswith("id.php") else b"OK"
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Rbn)
        threading.Thread(target=http_srv.serve_forever, daemon=True).start()
        feed = socket.create_server(("127.0.0.1", 0))
        login = []

        def serve_feed():
            conn, _ = feed.accept()
            conn.sendall(b"skimmer-for-linux telnet feed\r\nPlease enter your call: ")
            login.append(conn.recv(100))
            conn.sendall(b"N0CALL-#: Hello N0CALL, spots follow.\r\n")
            while not any(p[0].endswith("id.php") for p in posts):
                time.sleep(0.05)
            time.sleep(0.2)
            for line in (self.CQ, self.CQ40, self.BCN, "not a spot", self.CQ.replace("K1ABC", "K2XYZ")):
                conn.sendall(line.encode() + b"\r\n")
            time.sleep(1.5)
            conn.close()

        threading.Thread(target=serve_feed, daemon=True).start()
        cfg = self.cfg(cw_telnet_port=feed.getsockname()[1])

        class Settings:
            def get(self):
                return cfg

        with tempfile.TemporaryDirectory() as d:
            up = rbn.RbnUploader(Path(d), Settings(), primary=f"http://127.0.0.1:{http_srv.server_port}/rx/6",
                                 sntp_host="127.0.0.1", sys_root=Path(d))
            stopping = threading.Event()
            t = threading.Thread(target=up.run, args=(stopping,), daemon=True)
            t.start()
            deadline = time.time() + 10
            while time.time() < deadline and len(posts) < 5:
                time.sleep(0.05)
            stopping.set()
        http_srv.shutdown()
        feed.close()
        self.assertEqual(login[0], b"N0CALL\r\n\r\n")
        paths = [p[0] for p in posts]
        self.assertEqual(paths, ["/rx/6/id.php"] + ["/rx/6/s.php"] * 4)
        ident = posts[0][1]
        self.assertEqual((ident["skimCall"], ident["ClockNtp"]), ("N0CALL", False))
        spots = [p[1] for p in posts[1:]]
        self.assertEqual(spots[0]["s"], [["14020.0", "K1ABC", "1", "18", "24", "0", "1", "", "D:"]])
        self.assertEqual(spots[0]["h"], rbn.md5_hex("K1abc")[:8])
        self.assertEqual((spots[0]["t"], spots[0]["agg"], spots[0]["e"], spots[0]["fp"]),
                         ("s", "6.7", "N0CALL", "No data for computer fingerprint."))
        self.assertEqual(spots[1]["s"][0][:3], ["7020.0", "K1ABC", "1"])
        self.assertIn('"K1ABC\\/B"', posts[3][2])                         # "/" escaped as .NET does
        self.assertEqual(spots[2]["s"][0][:3], ["28170.4", "K1ABC/B", "4"])
        # the 4th spot is over the limit of 3 per 3 minutes: dropped, and the server is told
        self.assertEqual((spots[3]["t"], spots[3]["msg"]), ("log", "Throttle limit exceeded"))
        self.assertEqual((up.status["sent"], up.status["dropped"], up.status["node_id"]), (3, 1, "42"))


if __name__ == "__main__":
    unittest.main()
