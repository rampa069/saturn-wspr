import struct
import tempfile
import unittest
from pathlib import Path

from saturn_wspr import config, decoder, locator, uploaders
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


if __name__ == "__main__":
    unittest.main()
