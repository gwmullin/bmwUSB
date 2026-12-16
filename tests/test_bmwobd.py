#!/usr/bin/env python3
"""Tests for run/bmwobd.py (OBD-II telemetry) and its hooks in bmwcam.py.
Run: python3 tests/test_bmwobd.py

Nothing here needs a car, a dongle, Bluetooth or ffmpeg: the dongle is
bmwobd's own ELM327 emulator."""

import datetime
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "run"))
import bmwcam  # noqa: E402
import bmwobd  # noqa: E402


def read(path):
    with open(path) as f:
        return f.read()


def mp4(seconds):
    """Smallest file inspect_mp4 accepts as complete: ftyp, mdat, moov/mvhd."""
    def box(typ, payload):
        return struct.pack(">I4s", 8 + len(payload), typ) + payload
    mvhd = box(b"mvhd", b"\0" * 12 + struct.pack(">II", 1000, int(seconds * 1000)) + b"\0" * 80)
    return box(b"ftyp", b"isom" + b"\0" * 8) + box(b"mdat", b"x" * 16) + box(b"moov", mvhd)


class EnvTest(unittest.TestCase):
    """Points every bmwobd path at a temporary directory."""

    def setUp(self):
        self.saved_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("BMW_"):
                del os.environ[k]
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        os.environ["BMW_OBD_CONFIG"] = os.path.join(self.d, "obd.json")
        os.environ["BMW_OBD_DIR"] = os.path.join(self.d, "log")
        os.environ["BMW_OBD_STATUS"] = os.path.join(self.d, "status.json")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()


class FieldTest(unittest.TestCase):
    def test_encode_decode_round_trip(self):
        car = bmwobd.FakeCar().values(20)
        for f in bmwobd.FIELDS:
            if f.pid is None:
                continue
            enc = bmwobd.PID_ENCODERS.get(f.pid)
            data = enc(car) if enc else f.encode(car[f.key])
            self.assertEqual(len(data), f.nbytes, f.key)
            got = f.decode(data)
            self.assertAlmostEqual(got, car[f.key], delta=1, msg=f.key)

    def test_every_field_is_encodable_or_derived(self):
        for f in bmwobd.FIELDS:
            if f.pid is None:
                self.assertTrue(f.needs, f.key)
            else:
                self.assertTrue(f.encode or f.pid in bmwobd.PID_ENCODERS, f.key)

    def test_ev_known_answers(self):
        F = bmwobd.FIELD_BY_KEY
        self.assertAlmostEqual(F["hv_soc"].decode(bytes([0xC8])), 78.43, places=2)
        self.assertAlmostEqual(F["odometer"].decode(bytes.fromhex("0001E240")), 12345.6)
        self.assertAlmostEqual(F["odometer"].decode(bytes.fromhex("FFFFFFFF")), 429496729.5)
        # 400 V, 125.5 A out of the battery
        hv = bytes.fromhex("0700" + "6400" + "04E7")
        self.assertEqual(F["hv_voltage"].decode(hv), 400)
        self.assertAlmostEqual(F["hv_current"].decode(hv), 125.5)
        # current is signed: -30.2 A (regenerating, or charging)
        hv = bytes.fromhex("0700" + "6400" + "FED2")
        self.assertAlmostEqual(F["hv_current"].decode(hv), -30.2)
        power = F["hv_power"]
        self.assertAlmostEqual(power.compute({"hv_voltage": 400, "hv_current": -30.2}), -12.08)
        self.assertEqual(bmwobd.encode_hv({"hv_voltage": 400, "hv_current": -30.2}), hv)

    def test_ev_format(self):
        F = bmwobd.FIELD_BY_KEY
        self.assertEqual(bmwobd.format_value(F["hv_soc"], 78.43), "SOC 78.4%")
        self.assertEqual(bmwobd.format_value(F["hv_voltage"], 396.4), "HV 396V")
        self.assertEqual(bmwobd.format_value(F["hv_current"], -30.25), "AMP -30.2A")
        self.assertEqual(bmwobd.format_value(F["hv_power"], 45.06), "PWR 45.1kW")
        self.assertEqual(bmwobd.format_value(F["odometer"], 12345.6), "ODO 12346 km")
        self.assertEqual(bmwobd.format_value(F["odometer"], 16093.44, "imperial"),
                         "ODO 10000 mi")

    def test_is_supported(self):
        F = bmwobd.FIELD_BY_KEY
        self.assertTrue(bmwobd.is_supported(F["hv_power"], {0x9A}))
        self.assertFalse(bmwobd.is_supported(F["hv_power"], {0x0D}))
        self.assertTrue(bmwobd.is_supported(F["braking"], {0x0D}))
        self.assertFalse(bmwobd.is_supported(F["braking"], {0x9A}))
        self.assertTrue(bmwobd.is_supported(F["odometer"], {0xA6}))

    def test_known_answers(self):
        F = bmwobd.FIELD_BY_KEY
        self.assertEqual(F["rpm"].decode(bytes.fromhex("1AF8")), 1726)
        self.assertEqual(F["speed"].decode(bytes([88])), 88)
        self.assertEqual(F["coolant_temp"].decode(bytes([0x7B])), 83)
        self.assertAlmostEqual(F["throttle"].decode(bytes([255])), 100)
        self.assertAlmostEqual(F["voltage"].decode(bytes.fromhex("3732")), 14.13)

    def test_format(self):
        F = bmwobd.FIELD_BY_KEY
        self.assertEqual(bmwobd.format_value(F["speed"], 100), "100 km/h")
        self.assertEqual(bmwobd.format_value(F["speed"], 100, "imperial"), "62 mph")
        self.assertEqual(bmwobd.format_value(F["rpm"], 2150.25), "2150 rpm")
        self.assertEqual(bmwobd.format_value(F["throttle"], 33.7), "THR 34%")
        self.assertEqual(bmwobd.format_value(F["coolant_temp"], 90, "imperial"), "COOL 194°F")
        self.assertEqual(bmwobd.format_value(F["braking"], 1), "BRAKE")
        self.assertEqual(bmwobd.format_value(F["braking"], 0), "")
        self.assertEqual(bmwobd.format_value(F["timing_advance"], -0.01), "ADV 0.0°")


class SettingsTest(EnvTest):
    def test_parse_device(self):
        p = bmwobd.parse_device
        self.assertEqual(p("bt:00:1d:a5:68:98:8b"), ("bt", "00:1D:A5:68:98:8B", 1))
        self.assertEqual(p("00:1D:A5:68:98:8B@2"), ("bt", "00:1D:A5:68:98:8B", 2))
        self.assertEqual(p("tcp:192.168.0.10:35000"), ("tcp", "192.168.0.10", 35000))
        self.assertEqual(p("/dev/rfcomm0"), ("serial", "/dev/rfcomm0", 38400))
        self.assertEqual(p("/dev/ttyUSB0@115200"), ("serial", "/dev/ttyUSB0", 115200))
        for bad in ("bt:nope", "bt:00:1D:A5:68:98:8B@99", "tcp:host", "/dev/../etc/passwd",
                    "rfcomm0", "; rm -rf /"):
            with self.assertRaises(ValueError, msg=bad):
                p(bad)

    def test_validate(self):
        v = bmwobd.validate_settings
        s = v({})
        self.assertEqual(s["record"], bmwobd.DEFAULT_RECORD)
        self.assertEqual(s["burnin"], [])
        # burn-in only for recorded values; order follows FIELDS
        s = v({"record": ["rpm", "speed"], "burnin": ["rpm", "throttle", "speed"]})
        self.assertEqual(s["record"], ["speed", "rpm"])
        self.assertEqual(s["burnin"], ["speed", "rpm"])
        for bad in ({"record": ["warp_drive"]}, {"units": "furlongs"}, {"nope": 1},
                    {"burnin_position": "middle"}, {"device": "bt:xx"}, {"record": "speed"}, []):
            with self.assertRaises(ValueError, msg=bad):
                v(bad)

    def test_save_load_and_env_device(self):
        self.assertEqual(bmwobd.load_settings()["device"], "")
        os.environ["BMW_OBD_DEVICE"] = "tcp:127.0.0.1:35000"
        self.assertEqual(bmwobd.load_settings()["device"], "tcp:127.0.0.1:35000")
        bmwobd.save_settings({"device": "bt:00:1D:A5:68:98:8B", "units": "imperial"})
        s = bmwobd.load_settings()
        self.assertEqual((s["device"], s["units"]), ("bt:00:1D:A5:68:98:8B", "imperial"))
        # a damaged file falls back to defaults
        with open(os.environ["BMW_OBD_CONFIG"], "w") as f:
            f.write("{oops")
        self.assertEqual(bmwobd.load_settings()["units"], "metric")

    def test_web_set_and_get(self):
        sys.stdin, old = io.StringIO(json.dumps({"record": ["speed"], "burnin": ["speed"]})), sys.stdin
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(bmwobd.main(["web", "set"]), 0)
        finally:
            sys.stdin = old
        out = json.loads(buf.getvalue())
        self.assertEqual(out["settings"]["burnin"], ["speed"])
        self.assertEqual(out["status"]["state"], "not-running")
        self.assertIn("speed", [f["key"] for f in out["fields"]])
        sys.stdin, old = io.StringIO('{"units": "parsecs"}'), sys.stdin
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(bmwobd.main(["web", "set"]), 1)
        finally:
            sys.stdin = old
        self.assertIn("error", json.loads(buf.getvalue()))


class FakeDongle:
    """bmwobd.FakeCar answering over a socketpair, like a dongle would."""

    def __init__(self, car=None, old_clone=False):
        self.car = car or bmwobd.FakeCar()
        self.old_clone = old_clone
        self.ours, theirs = socket.socketpair()
        self.thread = threading.Thread(target=self.serve, args=(theirs,), daemon=True)
        self.thread.start()
        self.transport = bmwobd.Transport(self.ours.fileno(), self.ours.close)
        self.commands = []

    def serve(self, conn):
        buf = b""
        with conn:
            while True:
                try:
                    data = conn.recv(1024)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\r" in buf:
                    line, buf = buf.split(b"\r", 1)
                    cmd = line.decode()
                    self.commands.append(cmd)
                    if self.old_clone and cmd.startswith("01") and len(cmd) == 5:
                        answer = "?"
                    else:
                        answer = self.car.answer(cmd)
                    # echo on, like a real ELM327 before ATE0
                    conn.sendall(line + b"\r" + answer.encode() + b"\r\r>")


class ELMTest(unittest.TestCase):
    def test_init_and_read(self):
        car = bmwobd.FakeCar(supported={0x0C, 0x0D, 0x05, 0x49})
        dongle = FakeDongle(car)
        elm = bmwobd.ELM327(dongle.transport)
        elm.init()
        self.assertIn("ELM327", elm.version)
        self.assertTrue({0x0C, 0x0D, 0x05, 0x49} <= elm.supported)
        self.assertNotIn(0x11, elm.supported)
        speed = elm.read(bmwobd.FIELD_BY_KEY["speed"])
        self.assertIsInstance(speed, int)
        self.assertIsNone(elm.read(bmwobd.FIELD_BY_KEY["throttle"]))     # NO DATA
        self.assertIn("010D1", dongle.commands)
        dongle.transport.close()

    def test_multi_frame_answers(self):
        answers = bmwobd.ELM327._answers
        # headers and spaces off, as bmwobd sets them
        self.assertEqual(answers(["008", "0:419A070060C0", "1:04D80000000000"]),
                         ["419A070060C004D80000000000"])
        # with spaces, and a single-frame answer from another ECU after it
        self.assertEqual(answers(["008", "0: 41 9A 07 00 60 C0", "1: 04 D8 00 00 00 00 00",
                                  "41 0D 32"]),
                         ["419A070060C004D80000000000", "410D32"])
        self.assertEqual(answers(["410D32", "410D33"]), ["410D32", "410D33"])
        self.assertEqual(bmwobd.elm_format(bytes.fromhex("410D32")), "410D32")
        self.assertEqual(bmwobd.elm_format(bytes(range(16))),
                         "010\r0:000102030405\r1:060708090A0B0C\r2:0D0E0F00000000")

    def test_ev_values_over_the_wire(self):
        car = bmwobd.FakeCar(supported={0x0D, 0x5B, 0x9A, 0xA6})
        dongle = FakeDongle(car)
        elm = bmwobd.ELM327(dongle.transport)
        elm.init()
        self.assertTrue({0x5B, 0x9A, 0xA6} <= elm.supported)
        F = bmwobd.FIELD_BY_KEY
        want = car.values()
        cache = {}
        self.assertAlmostEqual(elm.read(F["hv_voltage"], cache), want["hv_voltage"], delta=1)
        self.assertAlmostEqual(elm.read(F["hv_current"], cache), want["hv_current"], delta=1)
        self.assertEqual(dongle.commands.count("019A1"), 1)     # one request for both
        self.assertAlmostEqual(elm.read(F["hv_soc"]), want["hv_soc"], delta=1)
        self.assertAlmostEqual(elm.read(F["odometer"]), want["odometer"], delta=1)
        self.assertIsNone(elm.read(F["rpm"]))
        dongle.transport.close()

    def test_old_clone_without_count_suffix(self):
        dongle = FakeDongle(old_clone=True)
        elm = bmwobd.ELM327(dongle.transport)
        elm.init()
        self.assertFalse(elm.count_suffix)
        self.assertIsNotNone(elm.read(bmwobd.FIELD_BY_KEY["rpm"]))
        dongle.transport.close()

    def test_bus_error_raises(self):
        class Broken(bmwobd.FakeCar):
            def answer(self, cmd):
                return "UNABLE TO CONNECT" if cmd.startswith("01") else super().answer(cmd)
        dongle = FakeDongle(Broken())
        elm = bmwobd.ELM327(dongle.transport)
        with self.assertRaises(bmwobd.ObdError):
            elm.init()
        dongle.transport.close()


class BrakeTest(unittest.TestCase):
    def test_estimate(self):
        b = bmwobd.BrakeEstimator()
        self.assertIsNone(b.update(0.0, {"speed": 80, "accel_pedal": 14}))
        self.assertEqual(b.update(1.0, {"speed": 79, "accel_pedal": 14}), 0)      # coasting
        self.assertEqual(b.update(2.0, {"speed": 70, "accel_pedal": 14}), 1)      # hard stop
        self.assertEqual(b.update(3.0, {"speed": 62, "accel_pedal": 40}), 0)      # pedal pressed
        self.assertIsNone(b.update(4.0, {"rpm": 900}))                            # no speed


class LogTest(EnvTest):
    def write_log(self, boot, rows, opened_m):
        os.makedirs(os.environ["BMW_OBD_DIR"], exist_ok=True)
        path = os.path.join(os.environ["BMW_OBD_DIR"], f"obd_{boot}_{int(opened_m):08d}.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"boot": boot, "m": opened_m, "t": 0, "fields": ["speed"]}) + "\n")
            for m, t, v in rows:
                f.write(json.dumps({"m": m, "t": t, "v": v}) + "\n")
            f.write('{"m": 99')      # cut off by a power loss
        return path

    def test_clock_fixed_afterwards(self):
        # The board booted with a stale clock (an hour slow), then bmwlive set
        # it at boottime 100. Samples from before that belong an hour later.
        real0 = 1_800_000_000
        rows = [(m, real0 + m - (3600 if m < 100 else 0), {"speed": m}) for m in range(50, 151, 10)]
        self.write_log("bootA", rows, 50)
        tl = bmwobd.TelemetryLog()
        self.assertEqual(tl.offsets["bootA"], real0)
        got = tl.samples(real0 + 60, real0 + 120)
        self.assertEqual([v["speed"] for _, v in got], [60, 70, 80, 90, 100, 110, 120])
        self.assertEqual(got[0][0], real0 + 60)

    def test_boots_kept_apart(self):
        self.write_log("bootA", [(10, 1000, {"speed": 1}), (20, 1010, {"speed": 2})], 10)
        self.write_log("bootB", [(5, 5000, {"speed": 3})], 5)
        tl = bmwobd.TelemetryLog()
        self.assertEqual([v["speed"] for _, v in tl.samples(0, 10000)], [1, 2, 3])
        self.assertEqual(tl.samples(2000, 4000), [])

    def test_writer_and_prune(self):
        w = bmwobd.SampleWriter(os.environ["BMW_OBD_DIR"], boot="bootW", keep_days=30, max_mb=500)
        for i in range(5):
            w.write({"speed": i}, ["speed"])
        w.close()
        tl = bmwobd.TelemetryLog()
        now = time.time()
        self.assertEqual([v["speed"] for _, v in tl.samples(now - 60, now + 60)], [0, 1, 2, 3, 4])
        old = self.write_log("bootOld", [(1, 1, {"speed": 0})], 1)
        os.utime(old, (now - 40 * 86400, now - 40 * 86400))
        bmwobd.prune_logs(os.environ["BMW_OBD_DIR"], keep_days=30, max_mb=500)
        self.assertFalse(os.path.exists(old))
        self.assertEqual(len(os.listdir(os.environ["BMW_OBD_DIR"])), 1)


class EnvFloatTest(EnvTest):
    def test_bad_values_fall_back(self):
        for value, want in (("", 30), ("45", 45), ("3o", 30), ("nan", 30), ("inf", 30), ("-2", 0)):
            os.environ["BMW_OBD_KEEP_DAYS"] = value
            self.assertEqual(bmwobd.env_float("BMW_OBD_KEEP_DAYS", 30, minimum=0), want, value)
        os.environ.pop("BMW_OBD_KEEP_DAYS")
        os.environ["BMW_OBD_BRAKE_DECEL"] = "five"
        self.assertEqual(bmwobd.brake_decel(), 5)

    def test_typo_doesnt_stop_logging(self):
        os.environ["BMW_OBD_KEEP_DAYS"] = "30d"
        os.environ["BMW_OBD_MAX_MB"] = "500MB"
        try:
            w = bmwobd.SampleWriter(os.environ["BMW_OBD_DIR"], boot="bootT")
            w.write({"speed": 1}, ["speed"])
            w.close()
            bmwobd.prune_logs(os.environ["BMW_OBD_DIR"])
        finally:
            del os.environ["BMW_OBD_KEEP_DAYS"], os.environ["BMW_OBD_MAX_MB"]
        now = time.time()
        self.assertEqual(len(bmwobd.TelemetryLog().samples(now - 60, now + 60)), 1)


STAMP = "2026-10-07_08-27-18"


class ChartTest(LogTest):
    """The OBD tab's charts (cgi-bin/obd.sh?since=... / ?minutes=...)."""

    NOW = float(int(time.time()) // 3600 * 3600)   # in the past, on a whole hour
    STATUS = {"state": "connected", "elm": "ELM327 v1.5", "values": {"speed": 50, "braking": 0}}

    def drive(self, boot, start, seconds, hz=10, mtime=None):
        rows = []
        for i in range(int(seconds * hz)):
            dt = i / hz
            v = {"speed": 36.0 + (i % 2) * 2, "rpm": 2000}
            if i % (5 * hz) == 0:
                v["coolant_temp"] = 90          # read every 5 s
            v["braking"] = 1 if 2 <= dt % 10 < 4 else 0
            rows.append((100 + dt, start + dt, v))
        path = self.write_log(boot, rows, 100)
        end = mtime if mtime is not None else start + seconds
        os.utime(path, (end, end))
        return path

    def query(self, **kw):
        kw.setdefault("now", self.NOW)
        kw.setdefault("status", self.STATUS)
        kw.setdefault("settings", bmwobd.DEFAULT_SETTINGS)
        return bmwobd.chart_query(**kw)

    def column(self, res, key):
        i = res["columns"].index(key)
        return [row[i] for row in res["samples"]]

    def test_live_one_second_averages(self):
        self.drive("bootL", self.NOW - 120, 120)
        res = self.query(since=0)
        self.assertEqual(res["columns"][:3], ["t", "speed", "rpm"])
        self.assertEqual(len(res["samples"]), 120)
        self.assertEqual(res["samples"][0][0], self.NOW - 120)       # bucket start
        self.assertEqual(set(self.column(res, "speed")), {37.0})       # 36 and 38 averaged
        self.assertTrue(res["running"])
        self.assertEqual(res["step"], 0)
        self.assertEqual(res["status"]["elm"], "ELM327 v1.5")
        self.assertEqual([c["key"] for c in res["current"]], ["speed", "braking"])
        # coolant is read every 5 s: its line may skip that long
        self.assertEqual(res["meta"]["coolant_temp"]["group"], "temp")
        self.assertGreaterEqual(res["meta"]["coolant_temp"]["gap"], 10)

    def test_live_since_repeats_the_newest_bucket(self):
        self.drive("bootL", self.NOW - 120, 120)
        res = self.query(since=self.NOW - 10.4)
        self.assertEqual(res["samples"][0][0], self.NOW - 11)
        self.assertEqual(len(res["samples"]), 11)

    def test_live_reads_only_the_end_of_the_file(self):
        self.drive("bootL", self.NOW - 3000, 3000)
        path = self.write_log("bootX", [], 1)  # nothing in it
        os.utime(path, (self.NOW - 50 * 86400,) * 2)
        res = self.query(since=self.NOW - 5)
        self.assertEqual(len(res["samples"]), 5)

    def test_history_averaged_and_braking_is_a_share(self):
        self.drive("bootH", self.NOW - 3600, 600)
        res = self.query(minutes=60, points=60)
        self.assertEqual(res["step"], 60)
        self.assertEqual(len(res["samples"]), 10)
        self.assertEqual(set(self.column(res, "braking")), {0.2})     # 2 s of every 10
        self.assertEqual(set(self.column(res, "speed")), {37.0})

    def test_long_ranges_use_a_cached_summary(self):
        path = self.drive("bootH", self.NOW - 20000, 600, mtime=self.NOW - 19000)
        first = self.query(minutes=24 * 60)
        cache = bmwobd.summary_path(path)
        self.assertTrue(os.path.exists(cache))
        with open(path, "a") as f:
            f.write("not read again\n")
        os.utime(path, (self.NOW - 19000,) * 2)
        os.utime(cache, (self.NOW - 18000,) * 2)
        self.assertEqual(self.query(minutes=24 * 60)["samples"], first["samples"])
        self.assertEqual(set(self.column(first, "speed")), {37.0})
        # a cached summary goes when its log does
        os.unlink(path)
        bmwobd.prune_logs(os.environ["BMW_OBD_DIR"], keep_days=30, max_mb=500)
        self.assertFalse(os.path.exists(cache))

    def test_active_file_not_cached(self):
        path = self.drive("bootA", time.time() - 600, 600, mtime=time.time())
        bmwobd.chart_query(minutes=24 * 60, status={}, settings=bmwobd.DEFAULT_SETTINGS)
        self.assertFalse(os.path.exists(bmwobd.summary_path(path)))

    def test_imperial_units(self):
        self.drive("bootL", self.NOW - 60, 60)
        settings = dict(bmwobd.DEFAULT_SETTINGS, units="imperial")
        res = self.query(since=0, settings=settings)
        self.assertAlmostEqual(self.column(res, "speed")[0], 37 * 0.621371, places=2)
        self.assertEqual(res["meta"]["speed"]["unit"], "mph")
        self.assertEqual(next(g for g in res["groups"] if g["id"] == "temp")["unit"], "°F")
        self.assertEqual(res["current"][0]["unit"], "mph")

    def test_every_field_has_a_group(self):
        keys = [k for _, _, ks, _ in bmwobd.chart_groups() for k in ks]
        self.assertEqual(sorted(keys), sorted(f.key for f in bmwobd.FIELDS))
        self.assertEqual(bmwobd.chart_groups()[-1][0], "status")

    def test_not_running(self):
        res = self.query(since=0, status={})
        self.assertEqual(res["status"]["state"], "not-running")
        self.assertFalse(res["running"])
        self.assertEqual(res["samples"], [])
        self.assertEqual(res["current"], [])

    def test_web_chart_checks_the_query(self):
        for qs in ("foo=1", "since=abc", "minutes=0", "points=99999&minutes=5"):
            with self.assertRaises(ValueError, msg=qs):
                bmwobd.web_chart(qs, status={}, settings=bmwobd.DEFAULT_SETTINGS)
        res = bmwobd.web_chart("minutes=15&points=90", status={}, settings=bmwobd.DEFAULT_SETTINGS)
        self.assertEqual(res["step"], 10)

    def test_cmd_web_chart(self):
        self.drive("bootL", time.time() - 30, 30, mtime=time.time())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(bmwobd.main(["web", "chart", "--query", "since=0"]), 0)
        self.assertIn("speed", json.loads(out.getvalue())["columns"])


def make_clipset():
    start = datetime.datetime.strptime(STAMP, "%Y-%m-%d_%H-%M-%S")
    cs = bmwcam.ClipSet("Manual")
    cs.clips["Front"] = bmwcam.Clip("", "", start, "Manual", "Front", STAMP)
    return cs


def log_drive(test, seconds=20, step=0.5):
    """Log the fake drive around STAMP, as the daemon would have."""
    start = bmwobd.start_epoch(make_clipset().start)
    boot_m = 1000.0
    rows = []
    car = bmwobd.FakeCar()
    brake = bmwobd.BrakeEstimator()
    t = -5.0
    while t <= seconds + 5:
        v = {k: round(x, 2) for k, x in car.values(t + 30).items()
             if k in ("speed", "rpm", "accel_pedal", "coolant_temp")}
        b = brake.update(t, v)
        if b is not None:
            v["braking"] = b
        rows.append((boot_m + t, start + t, v))
        t += step
    LogTest.write_log(test, "bootS", rows, boot_m - 5)
    return start


class SidecarTest(EnvTest):
    STAMP = STAMP

    def clipset(self):
        return make_clipset()

    def log_drive(self, seconds=20, step=0.5):
        return log_drive(self, seconds, step)

    def test_write_sidecars(self):
        self.log_drive()
        bmwobd.save_settings({"record": ["speed", "rpm", "braking", "throttle"]})
        out = os.path.join(self.d, "c", f"{self.STAMP}_Manual_Composite.mp4")
        data = bmwobd.write_sidecars(out, self.clipset(), 20)
        js, srt = bmwobd.sidecar_paths(out)
        self.assertTrue(js.endswith(f"{self.STAMP}_Manual_Telemetry.json"))
        self.assertTrue(srt.endswith(f"{self.STAMP}_Manual_Composite.srt"))
        on_disk = json.loads(read(js))
        self.assertEqual(on_disk, data)
        # throttle wasn't logged, accel_pedal/coolant weren't asked for
        self.assertEqual(data["columns"], ["t", "speed", "rpm", "braking"])
        ts = [r[0] for r in data["samples"]]
        self.assertGreaterEqual(min(ts), -1)
        self.assertLessEqual(max(ts), 21)
        self.assertEqual(data["duration"], 20)
        text = read(srt)
        self.assertIn("00:00:00,000 --> ", text)
        self.assertIn("km/h", text)
        self.assertIn("BRAKE", text)       # the fake drive brakes 5-15 s in
        # not rewritten once it exists
        os.utime(js, (1, 1))
        bmwobd.write_sidecars(out, self.clipset(), 20)
        self.assertEqual(os.path.getmtime(js), 1)

    def test_existing_sidecar_kept_srt_follows_settings(self):
        self.log_drive()
        bmwobd.save_settings({"record": ["speed", "rpm"]})
        out = os.path.join(self.d, "c", f"{self.STAMP}_Manual_Composite.mp4")
        bmwobd.write_sidecars(out, self.clipset(), 20)
        js, srt = bmwobd.sidecar_paths(out)
        recorded = read(js)
        self.assertIn("km/h", read(srt))
        # units changed: the .srt is rewritten, the sidecar stays as recorded
        bmwobd.save_settings({"record": ["speed"], "units": "imperial"})
        data = bmwobd.write_sidecars(out, self.clipset(), 20)
        self.assertEqual(read(js), recorded)
        self.assertEqual(data["columns"], ["t", "speed", "rpm"])
        self.assertIn("mph", read(srt))
        self.assertNotIn("km/h", read(srt))
        # unchanged settings: the .srt isn't touched
        os.utime(srt, (1, 1))
        bmwobd.write_sidecars(out, self.clipset(), 20)
        self.assertEqual(os.path.getmtime(srt), 1)
        # subtitles off: the .srt goes, the sidecar stays
        bmwobd.save_settings({"record": ["speed"], "srt": False})
        bmwobd.write_sidecars(out, self.clipset(), 20)
        self.assertFalse(os.path.exists(srt))
        self.assertEqual(read(js), recorded)
        # and back on
        bmwobd.save_settings({"record": ["speed"], "srt": True})
        bmwobd.write_sidecars(out, self.clipset(), 20)
        self.assertIn("km/h", read(srt))
        # nothing recorded any more: existing sidecars are still kept
        bmwobd.save_settings({"record": []})
        self.assertIsNotNone(bmwobd.write_sidecars(out, self.clipset(), 20))
        self.assertEqual(read(js), recorded)

    def test_no_telemetry_no_file(self):
        out = os.path.join(self.d, "c", f"{self.STAMP}_Manual_Composite.mp4")
        self.assertIsNone(bmwobd.write_sidecars(out, self.clipset(), 20))
        self.assertFalse(os.path.exists(bmwobd.sidecar_paths(out)[0]))

    def test_timeline_and_ass(self):
        sidecar = {"columns": ["t", "speed", "braking"], "duration": 10,
                   "samples": [[0.0, 10, 0], [0.3, 11, 0], [1.0, 20, 1], [8.0, 0, 0]]}
        tl = bmwobd.timeline(sidecar, ["speed", "braking"])
        # on a 0.25 s grid: the 0.3 s sample shows from 0.5 s
        self.assertEqual(tl[0], (0.0, 0.5, ["10 km/h"]))
        self.assertEqual(tl[1], (0.5, 1.0, ["11 km/h"]))
        brake = [e for e in tl if "BRAKE" in e[2]]
        self.assertEqual((brake[0][0], brake[-1][1]), (1.0, 6.25))   # stale after 5 s
        self.assertEqual(tl[-1], (8.0, 10, ["0 km/h"]))
        ass = bmwobd.ass_text(sidecar, ["speed", "braking"], 1920, 1080, position="top-right")
        self.assertIn("PlayResX: 1920", ass)
        self.assertIn(",9,", ass.split("Style: OBD,")[1])         # top-right alignment
        self.assertIn("Dialogue: 0,0:00:01.00,", ass)
        self.assertIn("{\\c&H3030FF&}BRAKE{\\c}", ass)
        self.assertIsNone(bmwobd.ass_text(sidecar, ["rpm"], 1920, 1080))

    def test_burnin_ass_respects_settings(self):
        sidecar = {"columns": ["t", "speed", "rpm"], "duration": 2, "samples": [[0, 50, 2000]]}
        path = os.path.join(self.d, "b.ass")
        self.assertEqual(bmwobd.burnin_ass(sidecar, path, 640, 360, bmwobd.validate_settings({})), [])
        st = bmwobd.validate_settings({"record": ["speed", "rpm", "throttle"],
                                       "burnin": ["rpm", "throttle"]})
        self.assertEqual(bmwobd.burnin_ass(sidecar, path, 640, 360, st), ["rpm"])
        self.assertIn("2000 rpm", read(path))


class DaemonTest(EnvTest):
    def run_daemon(self, car, record, seconds=2.5):
        """Run the daemon against car over TCP; returns the commands it sent."""
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        commands = []

        def serve():
            conn, _ = srv.accept()
            buf = b""
            with conn:
                while True:
                    try:
                        data = conn.recv(1024)
                    except OSError:
                        return
                    if not data:
                        return
                    buf += data
                    while b"\r" in buf:
                        line, buf = buf.split(b"\r", 1)
                        commands.append(line.decode())
                        conn.sendall(car.answer(line.decode()).encode() + b"\r\r>")
        threading.Thread(target=serve, daemon=True).start()
        bmwobd.save_settings({"device": f"tcp:127.0.0.1:{port}", "record": record})
        os.environ["BMW_OBD_INTERVAL"] = "0.05"
        daemon = bmwobd.Daemon(None)
        old_log, old_detail = bmwobd.log, bmwobd.detail
        bmwobd.log = bmwobd.detail = lambda *a: None
        try:
            threading.Timer(seconds, lambda: setattr(daemon, "stopping", True)).start()
            daemon.run()
        finally:
            bmwobd.log, bmwobd.detail = old_log, old_detail
            srv.close()
        return commands

    def test_ev_values_logged(self):
        car = bmwobd.FakeCar(supported={0x0D, 0x5B, 0x9A, 0xA6})
        commands = self.run_daemon(car, ["speed", "hv_soc", "hv_power", "odometer", "rpm"])
        status = bmwobd.read_status()
        self.assertEqual(set(status["supported"]),
                         {"speed", "braking", "hv_soc", "hv_voltage", "hv_current", "hv_power",
                          "odometer"})
        v = status["values"]
        self.assertAlmostEqual(v["hv_power"], v["hv_voltage"] * v["hv_current"] / 1000, places=2)
        now = time.time()
        samples = bmwobd.TelemetryLog().samples(now - 30, now + 30)
        keys = set().union(*(s.keys() for _, s in samples))
        # voltage and current are read for the power, but only what's chosen is logged
        self.assertEqual(keys, {"speed", "hv_soc", "hv_power", "odometer"})
        # once a second, one request for both voltage and current
        self.assertGreaterEqual(commands.count("019A1"), 2)
        self.assertLessEqual(commands.count("019A1"), 4)
        self.assertNotIn("010C1", commands)         # rpm isn't reported by this car

    def test_logs_from_emulator(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        car = bmwobd.FakeCar()

        def serve():
            conn, _ = srv.accept()
            buf = b""
            with conn:
                while True:
                    try:
                        data = conn.recv(1024)
                    except OSError:
                        return
                    if not data:
                        return
                    buf += data
                    while b"\r" in buf:
                        line, buf = buf.split(b"\r", 1)
                        conn.sendall(car.answer(line.decode()).encode() + b"\r\r>")
        threading.Thread(target=serve, daemon=True).start()
        bmwobd.save_settings({"device": f"tcp:127.0.0.1:{port}",
                              "record": ["speed", "rpm", "braking", "oil_temp"]})
        os.environ["BMW_OBD_INTERVAL"] = "0.05"
        daemon = bmwobd.Daemon(None)
        old_log = bmwobd.log
        bmwobd.log = lambda *a: None
        try:
            threading.Timer(2.5, lambda: setattr(daemon, "stopping", True)).start()
            daemon.run()
        finally:
            bmwobd.log = old_log
            srv.close()
        status = bmwobd.read_status()
        self.assertEqual(status["state"], "stopped")
        self.assertIn("speed", status["values"])
        self.assertEqual(status["elm"], "ELM327 v1.5")
        now = time.time()
        samples = bmwobd.TelemetryLog().samples(now - 30, now + 30)
        self.assertGreater(len(samples), 5)
        keys = set().union(*(v.keys() for _, v in samples))
        self.assertEqual(keys, {"speed", "rpm", "braking", "oil_temp"})
        # oil temperature is a slow value: read every 5 s, not every round
        self.assertEqual(sum(1 for _, v in samples if "oil_temp" in v), 1)


class FakeChar:
    def __init__(self, uuid, *properties):
        self.uuid = uuid
        self.properties = list(properties)


class FakeService:
    def __init__(self, uuid, *chars):
        self.uuid = uuid
        self.characteristics = list(chars)


def uuid16(x):
    return f"0000{x}-0000-1000-8000-00805f9b34fb"


def dongle_services():
    """GATT layout like BLE OBD dongles: generic services, a vendor one, and
    the serial data service (FFF0: notify FFF1, write FFF2)."""
    return [
        FakeService(uuid16("1800"), FakeChar(uuid16("2a00"), "read", "write")),
        FakeService(uuid16("180a"), FakeChar(uuid16("2a29"), "read")),
        FakeService("e7810a71-73ae-499d-8c15-faa9aef0c3f2",
                    FakeChar("bef8d6c9-9c21-4c9e-b632-bd58c1009f9f", "read", "write", "notify")),
        FakeService(uuid16("fff0"), FakeChar(uuid16("fff1"), "notify"),
                    FakeChar(uuid16("fff2"), "write", "write-without-response")),
    ]


def fake_bleak(car=None, services=dongle_services, fail_connect=False):
    """A stand-in for the bleak module, answering like bmwobd.FakeCar."""
    import types
    mod = types.ModuleType("bleak")
    car = car or bmwobd.FakeCar()
    log = {"writes": [], "response": [], "disconnected": False}

    class BleakClient:
        def __init__(self, address, disconnected_callback=None):
            self.address = address
            self.on_disconnect = disconnected_callback
            self.pending = b""
            self.services = None

        async def connect(self):
            if fail_connect:
                raise RuntimeError("Device with address XX was not found")
            self.services = services()

        async def start_notify(self, char, callback):
            self.callback = callback

        async def write_gatt_char(self, char, data, response=False):
            assert char.uuid == uuid16("fff2"), char.uuid
            assert len(data) <= 20
            log["writes"].append(bytes(data))
            log["response"].append(response)
            self.pending += data
            while b"\r" in self.pending:
                line, self.pending = self.pending.split(b"\r", 1)
                answer = (car.answer(line.decode()) + "\r\r>").encode()
                for i in range(0, len(answer), 20):     # notifications are small
                    self.callback(char, bytearray(answer[i:i + 20]))

        async def disconnect(self):
            log["disconnected"] = True

    class BleakScanner:
        @staticmethod
        async def discover(timeout=5):
            dev = types.SimpleNamespace(address="00:04:3e:9a:bc:de", name="OBDLink CX")
            return [dev]

    mod.BleakClient = BleakClient
    mod.BleakScanner = BleakScanner
    mod.log = log
    return mod


class BleTest(EnvTest):
    def setUp(self):
        super().setUp()
        self.saved = sys.modules.get("bleak")

    def tearDown(self):
        if self.saved is None:
            sys.modules.pop("bleak", None)
        else:
            sys.modules["bleak"] = self.saved
        super().tearDown()

    def test_parse(self):
        self.assertEqual(bmwobd.parse_device("ble:00:04:3e:9a:bc:de"), ("ble", "00:04:3E:9A:BC:DE", None))
        with self.assertRaises(ValueError):
            bmwobd.parse_device("ble:nope")

    def test_pick_characteristics(self):
        w, n, response = bmwobd.pick_characteristics(dongle_services())
        self.assertEqual((w.uuid, n.uuid, response), (uuid16("fff2"), uuid16("fff1"), False))
        # a dongle with one combined characteristic, written with response
        combined = [FakeService(uuid16("ffe0"), FakeChar(uuid16("ffe1"), "write", "notify"))]
        w, n, response = bmwobd.pick_characteristics(combined)
        self.assertIs(w, n)
        self.assertTrue(response)
        # named explicitly
        os.environ["BMW_OBD_BLE_WRITE"] = "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"
        os.environ["BMW_OBD_BLE_NOTIFY"] = "BEF8D6C9-9C21-4C9E-B632-BD58C1009F9F"
        w, n, _ = bmwobd.pick_characteristics(dongle_services())
        self.assertEqual(w.uuid, "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f")
        os.environ["BMW_OBD_BLE_WRITE"] = uuid16("abcd")
        with self.assertRaisesRegex(OSError, "BMW_OBD_BLE_WRITE"):
            bmwobd.pick_characteristics(dongle_services())
        del os.environ["BMW_OBD_BLE_WRITE"], os.environ["BMW_OBD_BLE_NOTIFY"]
        with self.assertRaisesRegex(OSError, "set BMW_OBD_BLE_WRITE"):
            bmwobd.pick_characteristics([FakeService(uuid16("1800"), FakeChar(uuid16("2a00"), "read"))])

    def test_elm_over_ble(self):
        sys.modules["bleak"] = mod = fake_bleak()
        t = bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")
        try:
            elm = bmwobd.ELM327(t)
            elm.init()
            self.assertIn("ELM327", elm.version)
            self.assertIn(0x0D, elm.supported)
            self.assertIsInstance(elm.read(bmwobd.FIELD_BY_KEY["speed"]), int)
            self.assertAlmostEqual(elm.read(bmwobd.FIELD_BY_KEY["voltage"]), 14.1, places=1)
        finally:
            t.close()
        self.assertTrue(mod.log["disconnected"])
        self.assertFalse(any(mod.log["response"]))      # write-without-response offered
        self.assertFalse(t.thread.is_alive())

    def test_disconnect_is_noticed(self):
        sys.modules["bleak"] = fake_bleak()
        t = bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")
        try:
            t.client.on_disconnect(t.client)
            with self.assertRaises(ConnectionError):
                t.read(1)
            with self.assertRaises(ConnectionError):
                t.write(b"ATZ\r")
        finally:
            t.close()

    def test_connect_failure_and_missing_bleak(self):
        sys.modules["bleak"] = fake_bleak(fail_connect=True)
        with self.assertRaisesRegex(OSError, "wasn't found: it's asleep"):
            bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")
        sys.modules["bleak"] = None         # import fails
        with self.assertRaisesRegex(OSError, "python3-bleak"):
            bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")

    def test_daemon_logs_over_ble(self):
        sys.modules["bleak"] = fake_bleak()
        bmwobd.save_settings({"device": "ble:00:04:3E:9A:BC:DE", "record": ["speed", "rpm"]})
        os.environ["BMW_OBD_INTERVAL"] = "0.05"
        daemon = bmwobd.Daemon(None)
        old_log, old_power = bmwobd.log, bmwobd.bt_power_on
        bmwobd.log, bmwobd.bt_power_on = (lambda *a: None), (lambda: None)
        try:
            threading.Timer(1.5, lambda: setattr(daemon, "stopping", True)).start()
            daemon.run()
        finally:
            bmwobd.log, bmwobd.bt_power_on = old_log, old_power
        now = time.time()
        samples = bmwobd.TelemetryLog().samples(now - 30, now + 30)
        self.assertGreater(len(samples), 3)
        self.assertEqual(set().union(*(v.keys() for _, v in samples)), {"speed", "rpm"})

    def test_scan_marks_ble_devices(self):
        sys.modules["bleak"] = fake_bleak()
        import subprocess
        real_run = bmwobd.subprocess.run

        def fake_run(cmd, **kw):
            out = ("Device 00:1D:A5:68:98:8B OBDII\n"
                   "Device 00:04:3E:9A:BC:DE 00-04-3E-9A-BC-DE\n"
                   "Device F0:99:B6:44:55:66 Phone\n") if cmd[-1] == "devices" else ""
            return subprocess.CompletedProcess(cmd, 0, out, "")
        bmwobd.subprocess.run = fake_run
        real_ready, bmwobd.bt_ready = bmwobd.bt_ready, (lambda: ["hci0"])
        try:
            devices = {d["address"]: d for d in bmwobd.bt_devices(scan_seconds=1)}
        finally:
            bmwobd.subprocess.run = real_run
            bmwobd.bt_ready = real_ready
        self.assertEqual(devices["00:04:3E:9A:BC:DE"],
                         {"address": "00:04:3E:9A:BC:DE", "name": "OBDLink CX", "ble": True, "likely_obd": True})
        self.assertFalse(devices["00:1D:A5:68:98:8B"]["ble"])
        self.assertFalse(devices["F0:99:B6:44:55:66"]["likely_obd"])

    def test_scan_marks_cached_ble_when_not_advertising(self):
        # When bleak sees nothing (e.g. a single-connection BLE dongle is still held
        # open by BlueZ and stopped advertising), bt_devices still recognizes OBDLink CX
        # by name and BLE GATT dongles from bluetoothctl info without misclassifying Classic SPP.
        sys.modules["bleak"] = None
        import subprocess
        real_run = bmwobd.subprocess.run
        infos = {
            "AA:BB:CC:DD:EE:02": ("Device AA:BB:CC:DD:EE:02 (public)\n"
                                  "\tUUID: Vendor specific (0000fff0-0000-1000-8000-00805f9b34fb)\n"),
            "AA:BB:CC:DD:EE:03": ("Device AA:BB:CC:DD:EE:03 (public)\n"
                                  "\tClass: 0x00001f00\n"
                                  "\tUUID: Serial Port (00001101-0000-1000-8000-00805f9b34fb)\n"),
        }

        def fake_run(cmd, **kw):
            if cmd[-1] == "devices":
                out = ("Device AA:BB:CC:DD:EE:01 OBDLink CX\n"
                       "Device AA:BB:CC:DD:EE:02 Vgate iCar\n"
                       "Device AA:BB:CC:DD:EE:03 OBDII\n")
            elif len(cmd) >= 3 and cmd[-2] == "info":
                out = infos.get(cmd[-1], "")
            else:
                out = ""
            return subprocess.CompletedProcess(cmd, 0, out, "")

        bmwobd.subprocess.run = fake_run
        real_ready, bmwobd.bt_ready = bmwobd.bt_ready, (lambda: ["hci0"])
        try:
            devices = {d["address"]: d for d in bmwobd.bt_devices(scan_seconds=0)}
        finally:
            bmwobd.subprocess.run = real_run
            bmwobd.bt_ready = real_ready
        self.assertTrue(devices["AA:BB:CC:DD:EE:01"]["ble"])
        self.assertTrue(devices["AA:BB:CC:DD:EE:02"]["ble"])
        self.assertFalse(devices["AA:BB:CC:DD:EE:03"]["ble"])

    def test_eof_retry_and_error_hint(self):
        # Transient D-Bus EOFError on first start_notify succeeds on retry;
        # persistent EOFError (dongle dropping an unpaired/stale bond) gives a clear hint.
        mod = fake_bleak()
        attempts = {"n": 0, "limit": 1}
        orig_start = mod.BleakClient.start_notify

        async def flaky_notify(client, char, cb):
            attempts["n"] += 1
            if attempts["n"] <= attempts["limit"]:
                raise EOFError()
            await orig_start(client, char, cb)

        mod.BleakClient.start_notify = flaky_notify
        sys.modules["bleak"] = mod
        t = bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")
        t.close()
        self.assertEqual(attempts["n"], 2)

        attempts["n"] = 0
        attempts["limit"] = 5
        with self.assertRaisesRegex(OSError, r"dropped during setup \(EOFError\).*5 minutes.*123456"):
            bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")

    def test_disconnects_stale_bluez_link_when_not_found(self):
        import subprocess
        state = {"bluez_connected": True, "disconnects": 0}
        mod = fake_bleak()
        orig_connect = mod.BleakClient.connect

        async def connect_when_free(client):
            if state["bluez_connected"]:
                raise RuntimeError(f"Device with address {client.address} was not found.")
            await orig_connect(client)

        mod.BleakClient.connect = connect_when_free
        sys.modules["bleak"] = mod
        real_run, real_which = bmwobd.subprocess.run, bmwobd.shutil.which

        def fake_run(cmd, **kw):
            if cmd[1:2] == ["info"]:
                out = f"Device {cmd[2]} (public)\n\tConnected: {'yes' if state['bluez_connected'] else 'no'}\n"
                return subprocess.CompletedProcess(cmd, 0, out, "")
            if cmd[1:2] == ["disconnect"]:
                state["bluez_connected"] = False
                state["disconnects"] += 1
                return subprocess.CompletedProcess(cmd, 0, "Successful disconnected\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        bmwobd.subprocess.run = fake_run
        bmwobd.shutil.which = lambda name: "/usr/bin/" + name
        try:
            t = bmwobd.open_transport("ble:00:04:3E:9A:BC:DE")
            t.close()
        finally:
            bmwobd.subprocess.run, bmwobd.shutil.which = real_run, real_which
        self.assertEqual(state["disconnects"], 1)

    def test_pause_aborts_inflight_ble_connect(self):
        import asyncio
        mod = fake_bleak()

        async def slow_connect(client):
            await asyncio.sleep(10)

        mod.BleakClient.connect = slow_connect
        sys.modules["bleak"] = mod
        t0 = time.monotonic()
        threading.Timer(0.15, lambda: bmwobd.pause_daemon(30)).start()
        try:
            with self.assertRaises(bmwobd.BlePaused):
                bmwobd.open_transport("ble:00:04:3E:9A:BC:DE", abort_if=bmwobd.daemon_paused)
        finally:
            bmwobd.resume_daemon()
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(mod.log["disconnected"])



class BluetoothReadyTest(unittest.TestCase):
    """bt_ready() against a fake sysfs and fake bluetoothctl/systemctl."""

    def setUp(self):
        import subprocess
        self.sp = subprocess
        self.tmp = tempfile.TemporaryDirectory()
        self.bt = os.path.join(self.tmp.name, "bluetooth")
        self.rfkill = os.path.join(self.tmp.name, "rfkill")
        os.makedirs(os.path.join(self.bt, "hci0"))
        os.makedirs(self.rfkill)
        self.calls = []
        self.show = "Controller 11:22:33:44:55:66 (public)\n\tPowered: yes\n"
        self.daemon_up = True
        self.state = os.path.join(self.tmp.name, "var-lib-bluetooth")
        os.makedirs(self.state)
        self.saved = (bmwobd.BT_SYSFS, bmwobd.RFKILL_SYSFS, bmwobd.BT_STATE,
                      bmwobd.subprocess.run, bmwobd.shutil.which)
        bmwobd.BT_SYSFS, bmwobd.RFKILL_SYSFS, bmwobd.BT_STATE = self.bt, self.rfkill, self.state
        bmwobd.subprocess.run = self.fake_run
        bmwobd.shutil.which = lambda name: "/usr/bin/" + name

    def tearDown(self):
        (bmwobd.BT_SYSFS, bmwobd.RFKILL_SYSFS, bmwobd.BT_STATE,
         bmwobd.subprocess.run, bmwobd.shutil.which) = self.saved
        self.tmp.cleanup()

    def fake_run(self, cmd, timeout=None, **kw):
        self.calls.append(cmd)
        if cmd[0] == "systemctl" and cmd[1] == "start":
            return self.sp.CompletedProcess(cmd, 0, b"", b"")
        if cmd[0] == "systemctl":
            return self.sp.CompletedProcess(cmd, 3, "x bluetooth.service\n  Active: failed (Result: exit-code)\n"
                                            "  Process: 300 ExecStart=bluetoothd (code=exited, status=226/NAMESPACE)\n", "")
        if not self.daemon_up:
            raise self.sp.TimeoutExpired(cmd, timeout, output=b"Waiting to connect to bluetoothd...")
        if cmd[1:] == ["show"]:
            return self.sp.CompletedProcess(cmd, 0, self.show, "")
        if cmd[1:] == ["power", "on"]:
            return self.sp.CompletedProcess(cmd, 0, "Changing power on succeeded\n", "")
        return self.sp.CompletedProcess(cmd, 0, "", "")

    def rfkill_switch(self, soft, hard):
        d = os.path.join(self.rfkill, "rfkill0")
        os.makedirs(d)
        for name, value in (("type", "bluetooth"), ("soft", soft), ("hard", hard)):
            with open(os.path.join(d, name), "w") as f:
                f.write(f"{value}\n")
        return d

    def test_ready(self):
        self.assertEqual(bmwobd.bt_ready(), ["hci0"])
        self.assertNotIn(["bluetoothctl", "power", "on"], self.calls)

    def test_no_bluetoothctl(self):
        bmwobd.shutil.which = lambda name: None
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "bluez"):
            bmwobd.bt_ready()

    def test_no_adapter(self):
        os.rmdir(os.path.join(self.bt, "hci0"))
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "no Bluetooth adapter"):
            bmwobd.bt_ready()
        self.assertEqual(self.calls, [])

    def test_daemon_down_says_why(self):
        self.daemon_up = False
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "(?s)isn't running.*226/NAMESPACE"):
            bmwobd.bt_ready()
        self.assertIn(["systemctl", "start", "bluetooth"], self.calls)
        # a start limit from earlier failures is cleared first
        self.assertLess(self.calls.index(["systemctl", "reset-failed", "bluetooth"]),
                        self.calls.index(["systemctl", "start", "bluetooth"]))

    def test_state_dir_link_gets_its_target_and_a_hint(self):
        os.rmdir(self.state)
        target = os.path.join(self.tmp.name, "mutable", "var", "lib", "bluetooth")
        os.symlink(target, self.state)
        self.daemon_up = False
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "re-run setup"):
            bmwobd.bt_ready()
        self.assertTrue(os.path.isdir(target))

    def test_no_controller(self):
        self.show = "No default controller available\n"
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "doesn't see the adapter"):
            bmwobd.bt_ready()

    def test_powers_on(self):
        self.show = "Controller 11:22:33:44:55:66 (public)\n\tPowered: no\n"
        bmwobd.bt_ready()
        self.assertIn(["bluetoothctl", "power", "on"], self.calls)

    def test_soft_block_is_lifted(self):
        d = self.rfkill_switch(1, 0)
        bmwobd.bt_ready()
        with open(os.path.join(d, "soft")) as f:
            self.assertEqual(f.read(), "0")

    def test_hard_block(self):
        self.rfkill_switch(0, 1)
        with self.assertRaisesRegex(bmwobd.BluetoothUnavailable, "hardware switch"):
            bmwobd.bt_ready()

    def test_scan_reports_the_problem(self):
        os.rmdir(os.path.join(self.bt, "hci0"))
        out = io.StringIO()
        with redirect_stdout(out):
            code = bmwobd.cmd_web(types_ns(action="scan", seconds=1))
        self.assertEqual(code, 1)
        self.assertIn("no Bluetooth adapter", json.loads(out.getvalue())["error"])



FAKE_BLUETOOTHCTL = r"""#!/usr/bin/env python3
# a stand-in for bluetoothctl's interactive mode; FAKE_BT says how the dongle behaves
import os, sys, time
mode = os.environ.get("FAKE_BT", "ok")
log_path = os.environ.get("FAKE_BT_LOG", "")
mac = "48:23:35:E5:0C:FC"
dev_path = "/org/bluez/hci0/dev_48_23_35_E5_0C_FC"
fff0 = f"{dev_path}/service0010"
fff1 = f"{fff0}/char0011"
fff2 = f"{fff0}/char0012"
# BlueZ bluetoothctl always registers an agent at startup (KeyboardDisplay unless --agent is given),
# so a later "agent KeyboardOnly" fails with "Failed to register agent object".
agent_cap = sys.argv[sys.argv.index("--agent") + 1] if "--agent" in sys.argv else "KeyboardDisplay"
default_agent = False
stale = mode == "stale-bond"
connected = mode == "stale-bond"
paired = False
selected_attr = None
def say(text):
    sys.stdout.write("\x1b[0;94m" + text + "\x1b[0m\n"); sys.stdout.flush()
def prompt(p="[bluetoothctl]> "):
    sys.stdout.write("\r\x1b[0;94m" + p + "\x1b[0m\n"); sys.stdout.flush()
def rec(line):
    if log_path:
        with open(log_path, "a") as f:
            f.write(line + "\n")
def run_smp(expected_pin="123456"):
    global paired
    if not default_agent or agent_cap != "KeyboardOnly":
        return False, "org.bluez.Error.AuthenticationRejected"
    if stale:
        return False, "org.bluez.Error.PageTimeout"
    if mode == "window-closed":
        return False, "org.bluez.Error.AuthenticationFailed"
    if mode == "generic-fail":
        return False, "org.bluez.Error.Failed"
    if mode == "confirm-redraw":
        # BlueZ prints "Request confirmation" before arming the "(yes/no):" prompt,
        # and redraws the prompt when [CHG] lines arrive.
        say("Request confirmation")
        time.sleep(0.05)
        sys.stdout.write("[agent] Confirm passkey 123456 (yes/no): ")
        sys.stdout.write(f"\r\x1b[K[CHG] Device {mac} RSSI: -58\n[agent] Confirm passkey 123456 (yes/no): ")
        sys.stdout.flush()
        ans1 = sys.stdin.readline().strip()
        rec("ANS1 " + ans1)
        say("Authorize service")
        time.sleep(0.05)
        sys.stdout.write("[agent] Authorize service 0000fff0-0000-1000-8000-00805f9b34fb (yes/no): ")
        sys.stdout.flush()
        ans2 = sys.stdin.readline().strip()
        rec("ANS2 " + ans2)
        paired = ans1 == "yes" and ans2 == "yes"
        return paired, "org.bluez.Error.AuthenticationFailed"
    say("Request passkey")
    sys.stdout.write("[agent] Enter passkey (number in 0-999999): "); sys.stdout.flush()
    key = sys.stdin.readline().strip()
    rec("KEY " + key)
    paired = key == expected_pin
    return paired, "org.bluez.Error.AuthenticationFailed"

rec("ARGV " + " ".join(sys.argv[1:]))
say("Agent registered")
for line in sys.stdin:
    cmd = line.strip()
    rec(cmd)
    if cmd.startswith("agent "):
        say("Failed to register agent object")
    elif cmd == "default-agent":
        default_agent = True
        say("Default agent request successful")
    elif cmd == f"remove {mac}":
        if stale:
            stale = False
            connected = False
            paired = False
            say("Device has been removed")
        else:
            say(f"Device {mac} not available")
    elif cmd in ("scan le", "scan on"):
        if cmd == "scan le" and mode == "no-scan-le":
            say("Invalid argument le")
            continue
        say("SetDiscoveryFilter success" if cmd == "scan le" else "Discovery started")
        if cmd == "scan le":
            say("Discovery started")
        if mode != "asleep" and not connected:
            name = "OBDII" if mode == "classic" else "OBDLink CX"
            say(f"[NEW] Device {mac} {name}")
            say(f"[CHG] Device {mac} RSSI: -60")
            say("[NEW] Device 62:A7:27:83:58:3E 62-A7-27-83-58-3E")
    elif cmd == "scan off":
        say("Discovery stopped")
    elif cmd == f"connect {mac}":
        say(f"Attempting to connect to {mac}")
        connected = True
        say(f"[CHG] Device {mac} Connected: yes")
        prompt("[OBDLink CX]> ")
        if mode != "ble-pair-fallback":
            say(f"[NEW] Primary Service (Handle 0x0010)\n\t{fff0}\n\t0000fff0-0000-1000-8000-00805f9b34fb\n\tVendor specific")
            say(f"[NEW] Characteristic (Handle 0x0011)\n\t{fff1}\n\t0000fff1-0000-1000-8000-00805f9b34fb\n\tVendor specific")
            say(f"[NEW] Characteristic (Handle 0x0012)\n\t{fff2}\n\t0000fff2-0000-1000-8000-00805f9b34fb\n\tVendor specific")
        say(f"[CHG] Device {mac} ServicesResolved: yes")
        say("Connection successful")
    elif cmd.startswith("gatt.select-attribute "):
        arg = cmd.split(None, 1)[1]
        if mode == "ble-pair-fallback":
            selected_attr = None
        elif arg in (fff1, "0000fff1-0000-1000-8000-00805f9b34fb"):
            selected_attr = fff1
            prompt("[OBDLink CX:/service0010/char0011]# ")
        elif arg in (fff2, "0000fff2-0000-1000-8000-00805f9b34fb"):
            selected_attr = fff2
            prompt("[OBDLink CX:/service0010/char0012]# ")
        else:
            selected_attr = None
    elif cmd == "gatt.notify on":
        if not selected_attr:
            say("No attribute selected")
            continue
        if mode in ("write-triggers-pair", "unencrypted-ble"):
            say("Notify started")
            continue
        if mode == "smp-timeout":
            # Real OBDLink CX outside its 5-minute power-on window drops SMP silently;
            # bluetoothctl only prints prompt redraws and unrelated BLE expiry noise.
            prompt("[OBDLink CX]> ")
            say("[DEL] Device 62:A7:27:83:58:3E 62-A7-27-83-58-3E")
            prompt("[OBDLink CX]> ")
            continue
        ok_smp, err = run_smp("123456")
        if ok_smp:
            say(f"[CHG] Device {mac} Bonded: yes")
            say(f"[CHG] Device {mac} Paired: yes")
            say("Notify started")
        else:
            say(f"Failed to start notify: {err}")
    elif cmd == "gatt.notify off":
        say("Notify stopped" if selected_attr else "No attribute selected")
    elif cmd.startswith("gatt.write "):
        if not selected_attr:
            say("No attribute selected")
            continue
        say(f"Attempting to write {selected_attr}")
        if mode == "write-triggers-pair":
            ok_smp, err = run_smp("123456")
            if ok_smp:
                say(f"[CHG] Device {mac} Bonded: yes")
                say(f"[CHG] Device {mac} Paired: yes")
            else:
                say(f"Failed to write: {err}")
    elif cmd == f"info {mac}":
        say(f"Device {mac} (public)\n\tConnected: {'yes' if connected else 'no'}\n\tPaired: {'yes' if paired else 'no'}")
    elif cmd.startswith("pair "):
        say(f"Attempting to pair with {mac}")
        connected = True
        say(f"[CHG] Device {mac} Connected: yes")
        # Real OBDLink CX ignores bare GAP/SMP Pair() without GATT FFF1/FFF2 access.
        if mode not in ("classic", "ble-pair-fallback", "unencrypted-ble"):
            prompt("[OBDLink CX]> ")
            continue
        if mode == "unencrypted-ble":
            say("Failed to pair: org.bluez.Error.AuthenticationFailed")
            continue
        ok_smp, err = run_smp("1234" if mode == "classic" else "123456")
        if ok_smp:
            say(f"[CHG] Device {mac} Paired: yes")
            say("Pairing successful")
        else:
            say(f"Failed to pair: {err}")
    elif cmd == f"cancel-pairing {mac}":
        say(f"Attempting to cancel pairing with {mac}")
        say("Cancel pairing successful")
    elif cmd.startswith("trust "):
        say(f"Changing {mac} trust succeeded")
    elif cmd == f"disconnect {mac}":
        connected = False
        say(f"Attempting to disconnect from {mac}")
        say("Successful disconnected")
    elif cmd == "quit":
        say("[DEL] Controller 11:22:33:44:55:66 BlueZ [default]")
        break
    else:
        say(f"Invalid command in menu main: {cmd}")
"""


class PairTest(EnvTest):
    MAC = "48:23:35:E5:0C:FC"

    def setUp(self):
        super().setUp()
        bindir = os.path.join(self.d, "bin")
        os.makedirs(bindir)
        exe = os.path.join(bindir, "bluetoothctl")
        with open(exe, "w") as f:
            f.write(FAKE_BLUETOOTHCTL)
        os.chmod(exe, 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
        self.bt_log = os.path.join(self.d, "bt.log")
        os.environ["FAKE_BT_LOG"] = self.bt_log
        self.real_ready, bmwobd.bt_ready = bmwobd.bt_ready, (lambda: ["hci0"])

    def tearDown(self):
        bmwobd.bt_ready = self.real_ready
        os.environ.pop("FAKE_BT_LOG", None)
        super().tearDown()

    def pair(self, mode, pin="123456", ble=True, timeout=4):
        if os.path.exists(self.bt_log):
            os.unlink(self.bt_log)
        os.environ["FAKE_BT"] = mode
        return bmwobd.bt_pair(self.MAC, pin, ble=ble, find_seconds=2, timeout=timeout)

    def bt_commands(self):
        return read(self.bt_log).splitlines() if os.path.exists(self.bt_log) else []

    def test_pairs_ble_on_demand_via_gatt_notify(self):
        # OBDLink CX ignores bare "pair <MAC>" and pairs when GATT FFF1 notify is enabled.
        ok, text = self.pair("ok")
        self.assertTrue(ok, text)
        self.assertIn("Paired: yes", text)
        self.assertFalse(os.path.exists(bmwobd.pause_path()))      # logger resumed
        cmds = self.bt_commands()
        self.assertIn("ARGV --agent KeyboardOnly", cmds)
        self.assertNotIn("agent KeyboardOnly", cmds)
        self.assertIn(f"remove {self.MAC}", cmds)
        self.assertIn("scan le", cmds)
        self.assertIn(f"connect {self.MAC}", cmds)
        self.assertIn("gatt.select-attribute /org/bluez/hci0/dev_48_23_35_E5_0C_FC/service0010/char0011", cmds)
        self.assertIn("gatt.notify on", cmds)
        self.assertIn("KEY 123456", cmds)
        self.assertNotIn(f"pair {self.MAC}", cmds)
        self.assertIn("gatt.notify off", cmds)
        self.assertLess(cmds.index(f"trust {self.MAC}"), cmds.index(f"disconnect {self.MAC}"))

    def test_pairs_when_write_characteristic_triggers_smp(self):
        ok, text = self.pair("write-triggers-pair")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertIn("gatt.select-attribute /org/bluez/hci0/dev_48_23_35_E5_0C_FC/service0010/char0012", cmds)
        self.assertIn("gatt.write 0x0d", cmds)
        self.assertIn("KEY 123456", cmds)

    def test_falls_back_to_pair_when_gatt_has_no_obd_notify(self):
        ok, text = self.pair("ble-pair-fallback")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertIn(f"connect {self.MAC}", cmds)
        self.assertIn(f"pair {self.MAC}", cmds)

    def test_classic_bluetooth_uses_direct_pair(self):
        ok, text = self.pair("classic", pin="1234", ble=False)
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertNotIn(f"connect {self.MAC}", cmds)
        self.assertIn(f"pair {self.MAC}", cmds)
        self.assertIn("KEY 1234", cmds)

    def test_replaces_stale_bond_and_disconnects(self):
        ok, text = self.pair("stale-bond")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertLess(cmds.index(f"remove {self.MAC}"), cmds.index("scan le"))
        self.assertLess(cmds.index(f"trust {self.MAC}"), cmds.index(f"disconnect {self.MAC}"))

    def test_confirmation_and_redraw_prompts(self):
        ok, text = self.pair("confirm-redraw")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertEqual([c for c in cmds if c.startswith("ANS")], ["ANS1 yes", "ANS2 yes"])
        self.assertFalse(any(c == "yes" for c in cmds))             # never sent as a shell command

    def test_scan_le_falls_back_to_scan_on(self):
        ok, text = self.pair("no-scan-le")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertIn("scan le", cmds)
        self.assertIn("scan on", cmds)

    def test_wrong_passkey(self):
        ok, text = self.pair("ok", pin="1234")
        self.assertFalse(ok)
        self.assertIn("5 minutes", text)
        self.assertIn(f"disconnect {self.MAC}", self.bt_commands())

    def test_bonding_window_closed(self):
        ok, text = self.pair("window-closed")
        self.assertFalse(ok)
        self.assertIn("plug it back in", text)
        self.assertIn("BMW's OBD port stays powered", text)

    def test_smp_timeout_cleans_up_strips_prompts_and_gives_ble_hint(self):
        # Reproduces the real-hardware failure when an OBDLink CX outside its 5-minute
        # window drops SMP without sending Pairing Failed: we still disconnect cleanly,
        # strip empty [OBDLink CX]> prompts and unrelated BLE devices, and show the hint.
        ok, text = self.pair("smp-timeout", timeout=1)
        self.assertFalse(ok)
        self.assertIn("5 minutes", text)
        self.assertIn("BMW's OBD port stays powered", text)
        self.assertNotIn("[OBDLink CX]>", text)
        self.assertNotIn("62:A7:27:83:58:3E", text)
        cmds = self.bt_commands()
        self.assertNotIn(f"pair {self.MAC}", cmds)                  # no second 35 s hang
        self.assertIn(f"disconnect {self.MAC}", cmds)

    def test_unencrypted_ble_dongle_hint(self):
        ok, text = self.pair("unencrypted-ble", timeout=2)
        self.assertFalse(ok)
        self.assertIn("needs no pairing", text)

    def test_generic_pair_failure_gives_ble_hint(self):
        # Even when ble=None, seeing "OBDLink CX" during scan classifies it as BLE.
        ok, text = self.pair("generic-fail", ble=None)
        self.assertFalse(ok)
        self.assertIn("5 minutes", text)

    def test_dongle_asleep(self):
        ok, text = self.pair("asleep")
        self.assertFalse(ok)
        self.assertIn("wasn't seen", text)

    def test_already_connected_needs_no_pairing(self):
        with open(bmwobd.status_path(), "w") as f:
            json.dump({"state": "connected", "device": f"ble:{self.MAC}", "updated": time.time()}, f)
        os.environ["PATH"] = "/nonexistent"
        ok, text = bmwobd.bt_pair(self.MAC, "123456", ble=True)
        self.assertTrue(ok)
        self.assertIn("connected", text)

    def test_daemon_steps_aside_while_pairing(self):
        self.assertFalse(bmwobd.daemon_paused())
        bmwobd.pause_daemon(30)
        self.assertTrue(bmwobd.daemon_paused())
        bmwobd.resume_daemon()
        self.assertFalse(bmwobd.daemon_paused())
        bmwobd.pause_daemon(-1)                                    # expired
        self.assertFalse(bmwobd.daemon_paused())
        # Default bt_pair timeout exceeds the Linux kernel's 30 s SMP_TIMEOUT.
        import inspect
        self.assertGreater(inspect.signature(bmwobd.bt_pair).parameters["timeout"].default, 30)


class BleErrorTest(unittest.TestCase):
    def test_messages(self):
        a = "48:23:35:E5:0C:FC"
        self.assertIn("timed out", str(bmwobd.ble_error(a, TimeoutError())))
        self.assertIn("wants pairing", str(bmwobd.ble_error(a, RuntimeError("[org.bluez.Error.NotPermitted] Insufficient Authentication"))))
        self.assertIn("asleep", str(bmwobd.ble_error(a, RuntimeError(f"Device with address {a} was not found."))))
        eof_msg = str(bmwobd.ble_error(a, EOFError()))
        self.assertIn("dropped during setup (EOFError)", eof_msg)
        self.assertIn("123456", eof_msg)
        self.assertIn("dropped during setup", str(bmwobd.ble_error(a, RuntimeError("failed to discover services, device disconnected"))))
        self.assertEqual(str(bmwobd.ble_error(a, RuntimeError("boom"))), f"BLE connection to {a} failed: boom")

def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)

class BmwcamHooksTest(EnvTest):
    def test_build_command_with_burnin(self):
        cs = bmwcam.ClipSet("Manual")
        start = datetime.datetime(2026, 10, 7, 8, 27, 18)
        for cam in ("Front", "Rear"):
            cs.clips[cam] = bmwcam.Clip(f"/in/{cam}.mp4", "", start, "Manual", cam, "2026-10-07_08-27-18")
        info = {"width": 1024, "height": 576, "fps": 30, "duration": 10, "codec": "h264", "has_audio": False}
        infos = {c: dict(info) for c in cs.cameras}
        self.assertEqual(bmwcam.composite_size(cs, infos), (1920, 540))
        cmd = bmwcam.build_command(cs, infos, "/out.mp4", "rkmpp", burnin=("/tmp/bmwburnin_x.ass", ["speed", "rpm"]))
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("[vout]format=yuv420p,ass=filename=/tmp/bmwburnin_x.ass,format=nv12[vburn]", graph)
        self.assertEqual(cmd[cmd.index("-map") + 1], "[vburn]")
        comment = next(a for a in cmd if a.startswith("comment="))
        self.assertEqual(bmwcam.comment_burnin(comment), ["speed", "rpm"])
        plain = bmwcam.build_command(cs, infos, "/out.mp4", "rkmpp")
        self.assertNotIn("ass=", plain[plain.index("-filter_complex") + 1])
        self.assertEqual(bmwcam.comment_burnin(next(a for a in plain if a.startswith("comment="))), [])
        with self.assertRaises(ValueError):
            bmwcam.burnin_filter("/tmp/it's:here.ass", "nv12")

    def test_burnin_command(self):
        cmd = bmwcam.build_burnin_command("/c.mp4", "/c.partial", "/tmp/bmwburnin_y.ass", ["speed"], "rkmpp",
                                          30, "Dashcam USB composite; cameras=Front; burnin=rpm")
        self.assertEqual(cmd[cmd.index("-hwaccel") + 1], "rkmpp")
        self.assertIn("format=yuv420p,ass=filename=/tmp/bmwburnin_y.ass,format=nv12", cmd)
        self.assertIn("comment=Dashcam USB composite; cameras=Front; burnin=speed", cmd)
        self.assertIn("hevc_rkmpp", cmd)

    def test_weblist_and_compose_list_carry_sidecars(self):
        root, store, composed = (os.path.join(self.d, x) for x in ("TeslaCam", "store", "composed"))
        day = "BMWClips/Manual/2026-10-07"
        os.makedirs(os.path.join(root, day))
        os.makedirs(store)
        rels = []
        for cam in ("Front", "Rear"):
            name = f"2026-10-07_08-27-18_Manual_Camera_{cam}.mp4"
            with open(os.path.join(store, name), "wb") as f:
                f.write(mp4(20) + b"\0" * 2000)
            os.symlink(os.path.join(store, name), os.path.join(root, day, name))
            rels.append(f"{day}/{name}")
        log_drive(self)
        lst, out_list, cmap = (os.path.join(self.d, x) for x in ("list", "outlist", "map"))
        with open(lst, "w") as f:
            f.write("".join(r + "\n" for r in rels))
        short, bmwcam.SHORT_BYTES = bmwcam.SHORT_BYTES, 100
        try:
            with redirect_stdout(io.StringIO()):
                rc = bmwcam.main(["compose-list", "--root", root, "--list", lst, "--out-root", composed,
                                  "--out-list", out_list, "--map", cmap, "--defer", os.path.join(self.d, "defer"),
                                  "--state", os.path.join(self.d, "state.json"), "--no-compose"])
        finally:
            bmwcam.SHORT_BYTES = short
        self.assertEqual(rc, 0)
        side = "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Telemetry.json"
        srt = "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.srt"
        self.assertEqual(sorted(read(out_list).split()), sorted([side, srt]))
        buf = io.StringIO()
        with redirect_stdout(buf):
            bmwcam.main(["weblist", "--root", root, "--composed-root", composed, "--cache", ""])
        rec = json.loads(buf.getvalue())["recordings"][0]
        self.assertEqual(rec["telemetry"], side)
        self.assertIsNone(rec["composite"])


if __name__ == "__main__":
    unittest.main()
