#!/usr/bin/env python3
"""Tests for run/bmwobd.py (OBD-II telemetry) and its hooks in bmwcam.py.
Run: python3 tests/test_bmwobd.py

Nothing here needs a car, a dongle, Bluetooth or ffmpeg: the dongle is
bmwobd's own ELM327 emulator."""

import datetime
import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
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


def fake_bleak(car=None, services=dongle_services, fail_connect=False, on_subscribe=None):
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
            if on_subscribe is not None:        # an encrypted dongle demands pairing here
                on_subscribe(self.address)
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
# a stand-in for bluetoothctl's interactive mode pairing a Classic dongle;
# FAKE_BT says how the dongle behaves
import os, sys, time
mode = os.environ.get("FAKE_BT", "ok")
log_path = os.environ.get("FAKE_BT_LOG", "")
mac = "48:23:35:E5:0C:FC"
# BlueZ bluetoothctl always registers an agent at startup (KeyboardDisplay unless --agent is given),
# so a later "agent KeyboardOnly" fails with "Failed to register agent object".
agent_cap = sys.argv[sys.argv.index("--agent") + 1] if "--agent" in sys.argv else "KeyboardDisplay"
default_agent = False
stale = mode == "stale-bond"
def say(text):
    sys.stdout.write("\x1b[0;94m" + text + "\x1b[0m\n"); sys.stdout.flush()
def rec(line):
    if log_path:
        with open(log_path, "a") as f:
            f.write(line + "\n")
def run_smp(expected_pin="1234"):
    if not default_agent or agent_cap != "KeyboardOnly":
        return False, "org.bluez.Error.AuthenticationRejected"
    if stale:
        return False, "org.bluez.Error.AlreadyExists"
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
        sys.stdout.write("[agent] Authorize service 00001101-0000-1000-8000-00805f9b34fb (yes/no): ")
        sys.stdout.flush()
        ans2 = sys.stdin.readline().strip()
        rec("ANS2 " + ans2)
        return ans1 == "yes" and ans2 == "yes", "org.bluez.Error.AuthenticationFailed"
    say("Request PIN code")
    sys.stdout.write("[agent] Enter PIN code: "); sys.stdout.flush()
    key = sys.stdin.readline().strip()
    rec("KEY " + key)
    return key == expected_pin, "org.bluez.Error.AuthenticationFailed"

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
            say("Device has been removed")
        else:
            say(f"Device {mac} not available")
    elif cmd == "scan on":
        say("Discovery started")
        if mode != "asleep":
            say(f"[NEW] Device {mac} OBDII")
            say(f"[CHG] Device {mac} RSSI: -60")
            say("[NEW] Device 62:A7:27:83:58:3E 62-A7-27-83-58-3E")
    elif cmd == "scan off":
        say("Discovery stopped")
    elif cmd.startswith("pair "):
        say(f"Attempting to pair with {mac}")
        say(f"[CHG] Device {mac} Connected: yes")
        ok_smp, err = run_smp()
        if ok_smp:
            say(f"[CHG] Device {mac} Paired: yes")
            say("Pairing successful")
        else:
            say(f"Failed to pair: {err}")
    elif cmd == f"cancel-pairing {mac}":
        say("Cancel pairing successful")
    elif cmd.startswith("trust "):
        say(f"Changing {mac} trust succeeded")
    elif cmd == "quit":
        say("[DEL] Controller 11:22:33:44:55:66 BlueZ [default]")
        break
    else:
        say(f"Invalid command in menu main: {cmd}")
"""


class ClassicPairTest(EnvTest):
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

    def pair(self, mode, pin="1234", timeout=4):
        if os.path.exists(self.bt_log):
            os.unlink(self.bt_log)
        os.environ["FAKE_BT"] = mode
        return bmwobd.bt_pair(self.MAC, pin, ble=False, find_seconds=2, timeout=timeout)

    def bt_commands(self):
        return read(self.bt_log).splitlines() if os.path.exists(self.bt_log) else []

    def test_pairs_with_pin(self):
        ok, text = self.pair("ok")
        self.assertTrue(ok, text)
        self.assertIn("Pairing successful", text)
        self.assertFalse(os.path.exists(bmwobd.pause_path()))      # logger resumed
        cmds = self.bt_commands()
        self.assertIn("ARGV --agent KeyboardOnly", cmds)
        self.assertNotIn("agent KeyboardOnly", cmds)
        self.assertIn(f"pair {self.MAC}", cmds)
        self.assertIn("KEY 1234", cmds)
        self.assertIn(f"trust {self.MAC}", cmds)
        self.assertNotIn(f"connect {self.MAC}", cmds)

    def test_replaces_stale_bond(self):
        ok, text = self.pair("stale-bond")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertLess(cmds.index(f"remove {self.MAC}"), cmds.index("scan on"))

    def test_confirmation_and_redraw_prompts(self):
        ok, text = self.pair("confirm-redraw")
        self.assertTrue(ok, text)
        cmds = self.bt_commands()
        self.assertEqual([c for c in cmds if c.startswith("ANS")], ["ANS1 yes", "ANS2 yes"])
        self.assertFalse(any(c == "yes" for c in cmds))             # never sent as a shell command

    def test_wrong_pin(self):
        ok, text = self.pair("ok", pin="0000")
        self.assertFalse(ok)
        self.assertIn("Check the PIN", text)
        self.assertNotIn("62:A7:27:83:58:3E", text)                # other devices' chatter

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
        # the pause outlasts a whole BLE pairing, which stays inside nginx's 120 s
        self.assertGreater(bmwobd.PAIR_PAUSE_SECONDS, bmwobd.PAIR_BUDGET_SECONDS + 10 + 15)
        self.assertLess(bmwobd.PAIR_BUDGET_SECONDS + 10 + 15, 120)


# ---------------------------------------------------------------------------
# Bluetooth LE pairing: a fake D-Bus library and a fake bluetoothd + OBDLink CX
# ---------------------------------------------------------------------------

import types as _types   # noqa: E402

MT = _types.SimpleNamespace(METHOD_CALL=1, METHOD_RETURN=2, ERROR=3, SIGNAL=4)
ADAPTER = "/org/bluez/hci0"
LTK_HEX = "00112233445566778899AABBCCDDEEFF"


class FakeVariant:
    def __init__(self, signature, value):
        self.signature, self.value = signature, value


class FakeDBusError(Exception):
    def __init__(self, name, text=""):
        super().__init__(text)
        self.name = name


class FakeMessage:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def reply(body=None, error=None):
    if error:
        return _types.SimpleNamespace(message_type=MT.ERROR, error_name=error, body=["fake"])
    return _types.SimpleNamespace(message_type=MT.METHOD_RETURN, error_name=None, body=body or [])


class FakeBluez:
    """bluetoothd and an encrypted BLE dongle (like the OBDLink CX), as far
    as pairing goes. The dongle demands encryption when notifications are
    turned on; without a bond BlueZ then asks the default agent for the
    passkey. window: the dongle's pairing window is open. dongle_bond: the
    dongle knows the host's bond. save_bond: BlueZ manages to store keys."""

    def __init__(self, state_dir, mac, window=True, passkey="123456", dongle_bond=False,
                 save_bond=True, host_bond=False):
        self.state_dir = state_dir
        self.mac = mac
        self.path = f"{ADAPTER}/dev_{mac.replace(':', '_')}"
        self.window = window
        self.passkey = passkey
        self.dongle_bond = dongle_bond
        self.save_bond = save_bond
        self.agents = {}            # (bus, path) -> (interface object, capability)
        self.defaults = []          # default agent queue, newest last
        self.buses = []
        self.calls = []
        self.pairable = False
        self.trusted = False
        self.paired = False
        self.known = True
        self.removed = 0
        self.asked = []
        self.no_bus = False
        if host_bond:
            self.write_bond()

    # -- bonds on disk --
    def bond_file(self):
        return os.path.join(self.state_dir, "11:22:33:44:55:66", self.mac, "info")

    def write_bond(self):
        os.makedirs(os.path.dirname(self.bond_file()), exist_ok=True)
        with open(self.bond_file(), "w") as f:
            f.write(f"[General]\nName=OBDLink CX\n\n[LongTermKey]\nKey={LTK_HEX}\n"
                    "Authenticated=1\nEncSize=16\nEDiv=1234\nRand=5678\n")

    def host_bonded(self):
        return os.path.exists(self.bond_file())

    # -- D-Bus --
    def default_agent(self):
        return self.agents[self.defaults[-1]][0] if self.defaults else None

    def emit(self, changes):
        msg = _types.SimpleNamespace(
            message_type=MT.SIGNAL, path=self.path, member="PropertiesChanged",
            body=["org.bluez.Device1", {k: FakeVariant("b", v) for k, v in changes.items()}, []])
        for bus in list(self.buses):
            for h in bus.handlers:
                h(msg)

    def objects(self):
        out = {ADAPTER: {"org.bluez.Adapter1": {
            "Address": FakeVariant("s", "11:22:33:44:55:66"), "Powered": FakeVariant("b", True),
            "Pairable": FakeVariant("b", self.pairable)}}}
        if self.known:
            out[self.path] = {"org.bluez.Device1": {
                "Address": FakeVariant("s", self.mac), "Name": FakeVariant("s", "OBDLink CX"),
                "Paired": FakeVariant("b", self.paired or self.host_bonded()),
                "Trusted": FakeVariant("b", self.trusted), "Connected": FakeVariant("b", False),
                "RSSI": FakeVariant("n", -60)}}
        return out

    def handle(self, bus, msg):
        m, body = msg.member, list(msg.body or [])
        self.calls.append(m)
        if m == "AddMatch":
            return reply()
        if m == "RegisterAgent":
            k = (bus, body[0])
            if k in self.agents:
                return reply(error="org.bluez.Error.AlreadyExists")
            self.agents[k] = (bus.objects[body[0]], body[1])
            return reply()
        if m == "RequestDefaultAgent":
            k = (bus, body[0])
            if k not in self.agents:
                return reply(error="org.bluez.Error.DoesNotExist")
            self.defaults = [d for d in self.defaults if d != k] + [k]
            return reply()
        if m == "UnregisterAgent":
            k = (bus, body[0])
            self.agents.pop(k, None)
            self.defaults = [d for d in self.defaults if d != k]
            return reply()
        if m == "GetManagedObjects":
            return reply([self.objects()])
        if m == "Set":
            iface, prop, var = body
            if prop == "Pairable":
                self.pairable = var.value
            elif prop == "Trusted":
                self.trusted = var.value
            return reply()
        if m == "RemoveDevice":
            self.removed += 1
            self.known = self.paired = False
            shutil.rmtree(os.path.dirname(self.bond_file()), ignore_errors=True)
            return reply()
        return reply(error="org.freedesktop.DBus.Error.UnknownMethod")

    def bus_gone(self, bus):
        self.buses = [b for b in self.buses if b is not bus]
        for k in [k for k in self.agents if k[0] is bus]:
            del self.agents[k]
        self.defaults = [d for d in self.defaults if d[0] is not bus]

    # -- the dongle (called by the fake bleak's start_notify) --
    def on_subscribe(self, address):
        self.known = True
        self.emit({"Connected": True})
        if self.host_bonded():
            if self.dongle_bond:
                return                      # encrypted with a key both know
            raise EOFError()                # the dongle doesn't know our key: drops
        if not self.window:
            raise EOFError()                # pairing window closed: drops silently
        agent = self.default_agent()
        if agent is None:
            raise EOFError()
        try:
            key = agent.RequestPasskey(self.path)
        except FakeDBusError:
            raise EOFError()
        self.asked.append(key)
        if int(key) != int(self.passkey):
            agent.Cancel()
            raise EOFError()
        self.dongle_bond = self.paired = True
        if self.save_bond:
            self.write_bond()
        self.emit({"Paired": True, "Bonded": True, "RSSI": -50})

    def api(self):
        bluez = self

        class ServiceInterface:
            def __init__(self, name):
                self.iface_name = name

        def method():
            return lambda fn: fn

        class MessageBus:
            def __init__(self, bus_type=None):
                self.objects, self.handlers, self.connected = {}, [], False

            async def connect(self):
                if bluez.no_bus:
                    raise OSError("no system bus")
                self.connected = True
                bluez.buses.append(self)
                return self

            def export(self, path, iface):
                self.objects[path] = iface

            def add_message_handler(self, h):
                self.handlers.append(h)

            async def call(self, msg):
                return bluez.handle(self, msg)

            def disconnect(self):
                self.connected = False
                bluez.bus_gone(self)

        return _types.SimpleNamespace(
            name="fake_dbus", version="0", MessageBus=MessageBus,
            BusType=_types.SimpleNamespace(SYSTEM=1), Message=FakeMessage, MessageType=MT,
            Variant=FakeVariant, DBusError=FakeDBusError, ServiceInterface=ServiceInterface,
            method=method)


class BlePairBase(EnvTest):
    MAC = "48:23:35:E5:0C:FC"

    def setUp(self):
        super().setUp()
        import bmwpair
        self.bmwpair = bmwpair
        self.saved = {"bleak": sys.modules.get("bleak"), "BT_STATE": bmwpair.BT_STATE,
                      "dbus_api": bmwpair.dbus_api, "_cmd": bmwpair._cmd,
                      "bt_ready": bmwobd.bt_ready, "log": bmwobd.log,
                      "bt_power_on": bmwobd.bt_power_on, "bluetoothctl": bmwobd.bluetoothctl}
        bmwpair.BT_STATE = os.path.join(self.d, "bt")
        os.makedirs(bmwpair.BT_STATE)
        bmwpair._cmd = lambda args, **kw: f"(stub: {' '.join(args)})"
        bmwobd.bt_ready = lambda: ["hci0"]
        bmwobd.bt_power_on = lambda: None
        bmwobd.bluetoothctl = lambda *a, **k: (0, "")
        self.logged = []
        bmwobd.log = lambda *a: self.logged.append(" ".join(map(str, a)))
        self.bmw_log = os.path.join(self.d, "bmw.log")
        os.environ["BMW_LOG_FILE"] = self.bmw_log
        os.environ["BMW_OBD_PAIR_DIR"] = os.path.join(self.d, "pairing")
        os.environ["BMW_OBD_CAPTURE_DIR"] = self.d

    def tearDown(self):
        bmwpair = self.bmwpair
        if self.saved["bleak"] is None:
            sys.modules.pop("bleak", None)
        else:
            sys.modules["bleak"] = self.saved["bleak"]
        bmwpair.BT_STATE, bmwpair.dbus_api, bmwpair._cmd = (
            self.saved["BT_STATE"], self.saved["dbus_api"], self.saved["_cmd"])
        bmwobd.bt_ready, bmwobd.log, bmwobd.bt_power_on, bmwobd.bluetoothctl = (
            self.saved["bt_ready"], self.saved["log"], self.saved["bt_power_on"],
            self.saved["bluetoothctl"])
        super().tearDown()

    def setup_dongle(self, **kw):
        self.bluez = FakeBluez(self.bmwpair.BT_STATE, self.MAC, **kw)
        api = self.bluez.api()
        self.bmwpair.dbus_api = lambda: api
        sys.modules["bleak"] = fake_bleak(on_subscribe=self.bluez.on_subscribe)
        return self.bluez

    def reports(self):
        return self.bmwpair.report_names(bmwobd.pair_dir())

    def bmw_log_text(self):
        return read(self.bmw_log) if os.path.exists(self.bmw_log) else ""


class BlePairTest(BlePairBase):
    def pair(self, passkey="123456"):
        return bmwobd.bt_pair(self.MAC, passkey, ble=True)

    def test_pairs_when_the_dongle_asks(self):
        bluez = self.setup_dongle()
        ok, text = self.pair()
        self.assertTrue(ok, text)
        self.assertIn("asked for the passkey and the bond is saved", text)
        self.assertEqual(bluez.asked, [123456])
        self.assertTrue(bluez.trusted)
        self.assertTrue(bluez.pairable)                 # turned on: BlueZ keeps the bond
        self.assertEqual(bluez.agents, {})              # unregistered and gone
        self.assertIn("RequestDefaultAgent", bluez.calls)
        self.assertEqual(self.reports(), [])
        self.assertFalse(os.path.exists(bmwobd.pause_path()))      # logger resumed
        self.assertTrue(self.bmwpair.is_bonded(self.MAC))

    def test_agent_registers_keyboard_only(self):
        bluez = self.setup_dongle()
        policy = self.bmwpair.AgentPolicy()
        agent = self.bmwpair.BluezAgent(policy)
        try:
            agent.ensure()
            agent.ensure()                              # AlreadyExists is fine
            self.assertEqual([c for _, c in bluez.agents.values()], ["KeyboardOnly"])
            self.assertEqual(len(bluez.defaults), 1)
        finally:
            agent.close()
        self.assertEqual(bluez.agents, {})

    def test_window_closed_keeps_a_report(self):
        bluez = self.setup_dongle(window=False)
        ok, text = self.pair()
        self.assertFalse(ok)
        self.assertIn("pairing window is closed", text)
        self.assertIn("plug it back in", text)
        self.assertIn("Full report", text)
        self.assertEqual(bluez.removed, 0)
        reports = self.reports()
        self.assertEqual(len(reports), 1)
        report = read(os.path.join(bmwobd.pair_dir(), reports[0]))
        self.assertIn("result: FAILED", report)
        self.assertIn("bleak: subscribing to notifications", report)
        self.assertIn("bluez: dongle Connected=True", report)
        self.assertIn("====== bond storage ======", report)
        self.assertIn("====== bmwobd ======", report)
        log_text = self.bmw_log_text()
        self.assertIn("pairing debug 48:23:35:E5:0C:FC: pairing (Pair button) FAILED", log_text)
        self.assertIn("full report:", log_text)

    def test_wrong_passkey(self):
        bluez = self.setup_dongle()
        ok, text = self.pair("111111")
        self.assertFalse(ok)
        self.assertIn(111111, bluez.asked)
        self.assertIn("asked for the passkey", text)
        self.assertIn("agent: Cancel", read(os.path.join(bmwobd.pair_dir(), self.reports()[0])))

    def test_working_bond_is_left_alone(self):
        bluez = self.setup_dongle(host_bond=True, dongle_bond=True)
        ok, text = self.pair()
        self.assertTrue(ok, text)
        self.assertIn("already paired", text.lower())
        self.assertEqual(bluez.removed, 0)
        self.assertEqual(bluez.asked, [])

    def test_stale_bond_is_replaced(self):
        bluez = self.setup_dongle(host_bond=True, dongle_bond=False)
        ok, text = self.pair()
        self.assertTrue(ok, text)
        self.assertEqual(bluez.removed, 1)
        self.assertEqual(bluez.asked, [123456])
        self.assertTrue(self.bmwpair.is_bonded(self.MAC))

    def test_bond_not_saved(self):
        self.setup_dongle(save_bond=False)
        ok, text = self.pair()
        self.assertFalse(ok)
        self.assertIn("didn't save the bond", text)
        self.assertIn("bind-mounts", text)

    def test_no_dbus_module(self):
        self.setup_dongle()
        self.bmwpair.dbus_api = lambda: None
        ok, text = self.pair()
        self.assertFalse(ok)
        self.assertIn("pairing agent couldn't start", text)
        self.assertIn("python3-dbus-fast", text)

    def test_unencrypted_dongle_needs_nothing(self):
        self.setup_dongle()
        sys.modules["bleak"] = fake_bleak()             # never asks for encryption
        ok, text = self.pair()
        self.assertTrue(ok, text)
        self.assertIn("works without pairing", text)

    def test_keys_never_reach_reports_or_logs(self):
        self.setup_dongle(host_bond=True, dongle_bond=False, window=False)
        ok, _ = self.pair()
        self.assertFalse(ok)
        report = read(os.path.join(bmwobd.pair_dir(), self.reports()[0]))
        self.assertIn("stored bond before state='LE bond (long term key)", report)
        self.assertIn("removed the old bond", report)   # the dongle refused it
        self.assertNotIn(LTK_HEX, report)
        self.assertNotIn(LTK_HEX, self.bmw_log_text())


class ForgetTest(BlePairBase):
    OTHER = "AA:BB:CC:00:11:22"

    def paired_list(self, *devices):
        out = "".join(f"Device {mac} {name}\n" for mac, name in devices)
        calls = self.btctl_calls = []

        def fake(*args, **kw):
            calls.append(args)
            return (0, out) if args[:2] == ("devices", "Paired") else (0, "")
        bmwobd.bluetoothctl = fake

    def test_forgets_the_configured_dongle_and_resumes_the_logger(self):
        bluez = self.setup_dongle(host_bond=True)
        bmwobd.save_settings({"device": f"ble:{self.MAC}"})
        self.paired_list((self.MAC, "OBDLink CX"), (self.OTHER, "Phone"))
        ok, text = bmwobd.bt_forget()
        self.assertTrue(ok, text)
        self.assertEqual(bluez.removed, 1)
        self.assertFalse(self.bmwpair.is_bonded(self.MAC))
        self.assertIn("OBDLink CX (48:23:35:E5:0C:FC): forgotten (it had LE bond", text)
        self.assertIn("via D-Bus", text)
        self.assertIn("unplug it and plug it back in", text)
        self.assertNotIn(self.OTHER, text)                  # the phone is left alone
        self.assertFalse(os.path.exists(bmwobd.pause_path()))
        self.assertTrue(any("forget: OBDLink CX" in m for m in self.logged))

    def test_unknown_dongle_is_not_an_error(self):
        self.setup_dongle(host_bond=False)
        self.bluez.known = False
        ok, text = bmwobd.bt_forget([self.MAC])
        self.assertTrue(ok, text)
        self.assertIn("the board had no pairing with it", text)

    def test_falls_back_to_bluetoothctl_without_dbus(self):
        self.setup_dongle(host_bond=False)
        self.bmwpair.dbus_api = lambda: None
        self.paired_list()
        ok, text = bmwobd.bt_forget([self.MAC])
        self.assertTrue(ok, text)
        self.assertIn(("remove", self.MAC), self.btctl_calls)
        self.assertIn("via bluetoothctl", text)

    def test_bond_left_on_disk_is_a_failure(self):
        self.setup_dongle(host_bond=True)
        self.bmwpair.dbus_api = lambda: None              # bluetoothctl "removes" nothing
        self.paired_list()
        ok, text = bmwobd.bt_forget([self.MAC])
        self.assertFalse(ok)
        self.assertIn("its bond is still in", text)

    def test_all_includes_bonds_bluetoothd_does_not_list(self):
        bluez = self.setup_dongle(host_bond=True)
        self.paired_list((self.OTHER, "Phone"))
        self.assertEqual(bmwobd.paired_devices(), [(self.MAC, ""), (self.OTHER, "Phone")]
                         if self.MAC < self.OTHER else [(self.OTHER, "Phone"), (self.MAC, "")])
        ok, text = bmwobd.bt_forget(everything=True)
        self.assertTrue(ok, text)
        self.assertEqual(bluez.removed, 1)          # the fake bluez knows only the CX...
        self.assertIn("Phone (AA:BB:CC:00:11:22): the board had no pairing", text)

    def test_nothing_configured(self):
        with self.assertRaises(ValueError):
            bmwobd.bt_forget()
        with self.assertRaises(ValueError):
            bmwobd.bt_forget(["nonsense"])

    def test_cli_all_asks_first(self):
        bluez = self.setup_dongle(host_bond=True)
        self.paired_list((self.MAC, "OBDLink CX"))
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO("")):
            self.assertEqual(bmwobd.main(["bt-forget", "--all"]), 1)
        self.assertIn("every paired Bluetooth device", out.getvalue())
        self.assertEqual(bluez.removed, 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(bmwobd.main(["bt-forget", "--all", "--yes"]), 0)
        self.assertEqual(bluez.removed, 1)

    def test_web_forget(self):
        bluez = self.setup_dongle(host_bond=True)
        bmwobd.save_settings({"device": f"ble:{self.MAC}"})
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO("{}")):
            self.assertEqual(bmwobd.main(["web", "forget"]), 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"], data)
        self.assertEqual(bluez.removed, 1)


class BleDaemonPairTest(BlePairBase):
    def run_daemon(self, seconds):
        bmwobd.save_settings({"device": f"ble:{self.MAC}", "record": ["speed", "rpm"]})
        os.environ["BMW_OBD_INTERVAL"] = "0.05"
        daemon = bmwobd.Daemon(None)
        threading.Timer(seconds, lambda: setattr(daemon, "stopping", True)).start()
        daemon.run()
        return daemon

    def test_logger_pairs_a_freshly_plugged_dongle(self):
        bluez = self.setup_dongle()
        self.run_daemon(2.0)
        self.assertEqual(bluez.asked, [123456])
        self.assertTrue(self.bmwpair.is_bonded(self.MAC))
        self.assertTrue(any("pairing agent is ready" in m for m in self.logged), self.logged)
        self.assertTrue(any("paired with" in m for m in self.logged), self.logged)
        self.assertTrue(any("connected to" in m for m in self.logged), self.logged)
        self.assertEqual(bluez.agents, {})              # dropped once bonded
        now = time.time()
        self.assertGreater(len(bmwobd.TelemetryLog().samples(now - 30, now + 30)), 3)
        self.assertEqual(self.reports(), [])

    def test_logger_reports_a_failed_pairing_once(self):
        bluez = self.setup_dongle(window=False)
        os.environ["BMW_OBD_PAIR_REPORT_MINUTES"] = "30"
        real_sleep = bmwobd.Daemon.sleep
        bmwobd.Daemon.sleep = lambda self, s: real_sleep(self, min(s, 0.2))   # retry quickly
        try:
            daemon = self.run_daemon(4.0)
        finally:
            bmwobd.Daemon.sleep = real_sleep
        self.assertGreater(bluez.calls.count("RegisterAgent"), 1)              # re-checked each try
        self.assertEqual(len(self.reports()), 1)                               # throttled
        self.assertTrue(daemon.needs_pairing)
        status = json.loads(read(bmwobd.status_path()))
        self.assertTrue(status.get("needs_pairing"))
        self.assertIn("pairing debug", self.bmw_log_text())
        self.assertIn("logger connection (dongle not paired yet) FAILED", self.bmw_log_text())

    def test_logger_flags_a_stale_bond_but_keeps_it(self):
        bluez = self.setup_dongle(host_bond=True, dongle_bond=False)
        real_sleep = bmwobd.Daemon.sleep
        bmwobd.Daemon.sleep = lambda self, s: real_sleep(self, min(s, 0.1))
        try:
            daemon = self.run_daemon(9.0)       # each try is two EOFs a second apart
        finally:
            bmwobd.Daemon.sleep = real_sleep
        self.assertTrue(daemon.bond_refused, self.logged)
        self.assertEqual(bluez.removed, 0)                  # only Pair removes bonds
        self.assertTrue(self.bmwpair.is_bonded(self.MAC))
        self.assertEqual(bluez.agents, {})                  # no agent: it has a bond
        self.assertEqual(len(self.reports()), 1)                           # throttled
        report = read(os.path.join(bmwobd.pair_dir(), self.reports()[0]))
        self.assertIn("the dongle is paired, but 2 connections in a row reached it", report)
        self.assertIn("logger connection (dongle paired)", report)
        self.assertIn("no HCI capture", report)        # the 2nd attempt tried to capture
        self.assertTrue(any("keeps refusing the bond" in m for m in self.logged))
        status = json.loads(read(bmwobd.status_path()))
        self.assertTrue(status.get("bond_refused"))
        self.assertTrue(any("failed: BLE connection" in a for a in status["recent_attempts"]))

    def test_paired_dongle_failing_after_connecting_is_reported(self):
        self.setup_dongle(host_bond=True, dongle_bond=True)
        mod = fake_bleak()

        async def broken_notify(client, char, cb):
            raise RuntimeError("org.bluez.Error.Failed: Operation failed with ATT error: 0x0e")
        mod.BleakClient.start_notify = broken_notify
        sys.modules["bleak"] = mod
        real_sleep = bmwobd.Daemon.sleep
        bmwobd.Daemon.sleep = lambda self, s: real_sleep(self, min(s, 0.1))
        try:
            daemon = self.run_daemon(1.5)
        finally:
            bmwobd.Daemon.sleep = real_sleep
        self.assertFalse(daemon.bond_refused)
        self.assertFalse(daemon.needs_pairing)          # it's paired; just not working
        self.assertEqual(len(self.reports()), 1)
        report = read(os.path.join(bmwobd.pair_dir(), self.reports()[0]))
        self.assertIn("ATT error: 0x0e", report)
        self.assertIn("bleak: subscribing to notifications", report)
        self.assertIn("recent connection attempts (newest last):", report)
        self.assertIn("====== bmwobd log (latest lines) ======", report)

    def test_connected_attempts_are_listed(self):
        self.setup_dongle(host_bond=True, dongle_bond=True)
        self.run_daemon(1.0)
        status = json.loads(read(bmwobd.status_path()))
        self.assertTrue(any(" connected: " in a for a in status["recent_attempts"]), status)
        self.assertIn("connected: ", bmwobd.obd_state_text())

    def test_asleep_dongle_is_not_a_pairing_failure(self):
        self.setup_dongle()
        sys.modules["bleak"] = fake_bleak(fail_connect=True)
        daemon = self.run_daemon(1.0)
        self.assertEqual(self.reports(), [])
        self.assertFalse(daemon.needs_pairing)

    def test_web_pair_answers_plain_json(self):
        self.setup_dongle()
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stdin",
                                                     io.StringIO(json.dumps({"address": self.MAC,
                                                                             "pin": "123456",
                                                                             "ble": True}))):
            with mock.patch.object(bmwobd, "log", lambda *a: print("bmwobd:", *a)):
                bmwobd.main(["web", "pair"])
        data = json.loads(out.getvalue())       # nothing but the JSON answer
        self.assertTrue(data["ok"], data)

    def test_web_diag_and_probe(self):
        self.setup_dongle(window=False)
        bmwobd.save_settings({"device": f"ble:{self.MAC}"})
        ok, _ = bmwobd.bt_pair(self.MAC, "123456", ble=True)
        self.assertFalse(ok)
        out = io.StringIO()
        with redirect_stdout(out):
            bmwobd.main(["web", "probe"])
        data = json.loads(out.getvalue())
        self.assertEqual(len(data["reports"]), 1)
        self.assertIn("result: FAILED", data["report"])
        self.assertIn("====== bond storage ======", data["probe"])
        self.assertIn(f"dongle {self.MAC}", data["probe"])
        self.assertTrue(os.path.exists(os.path.join(bmwobd.pair_dir(), "probe_latest.txt")))
        out = io.StringIO()
        with redirect_stdout(out):
            bmwobd.main(["bt-probe", "--latest"])
        self.assertIn("latest failed-pairing report", out.getvalue())


class PairToolsTest(unittest.TestCase):
    def setUp(self):
        import bmwpair
        self.bmwpair = bmwpair
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_policy_only_answers_for_the_dongle(self):
        bp = self.bmwpair
        policy = bp.AgentPolicy()
        plog = bp.PairLog("48:23:35:E5:0C:FC", "test")
        policy.plog = plog
        policy.allow("48:23:35:e5:0c:fc", "123456")
        dev = "/org/bluez/hci0/dev_48_23_35_E5_0C_FC"
        self.assertEqual(policy.request_passkey(dev), 123456)
        self.assertEqual(policy.request_pin_code(dev), "123456")
        policy.request_confirmation(dev, 42)
        policy.request_authorization(dev)
        policy.authorize_service(dev, "0000fff0-0000-1000-8000-00805f9b34fb")
        with self.assertRaises(bp.Rejected):
            policy.request_passkey("/org/bluez/hci0/dev_11_22_33_44_55_66")
        with self.assertRaises(bp.Rejected):
            policy.request_authorization("/org/bluez/hci0/dev_11_22_33_44_55_66")
        self.assertEqual(policy.requests, 5)
        self.assertTrue(plog.has("agent"))
        self.assertIn("refused (not the OBD dongle)", plog.text())
        self.assertNotIn("123456", plog.text())          # the passkey isn't logged
        policy.allow("48:23:35:E5:0C:FC", "1234567")
        with self.assertRaises(bp.Rejected):
            policy.request_passkey(dev)                   # passkeys have 6 digits at most
        with self.assertRaises(ValueError):
            policy.allow("48:23:35:E5:0C:FC", "12ab")

    def test_agent_interface_turns_refusals_into_dbus_errors(self):
        bp = self.bmwpair
        api = FakeBluez(self.d, "48:23:35:E5:0C:FC").api()
        policy = bp.AgentPolicy()
        policy.allow("48:23:35:E5:0C:FC")
        iface = bp.make_agent_interface(api, policy)
        self.assertEqual(iface.RequestPasskey("/org/bluez/hci0/dev_48_23_35_E5_0C_FC"), 123456)
        with self.assertRaises(FakeDBusError) as cm:
            iface.RequestPasskey("/org/bluez/hci0/dev_11_22_33_44_55_66")
        self.assertEqual(cm.exception.name, "org.bluez.Error.Rejected")
        iface.Cancel()
        iface.Release()

    def test_agent_logs_dongle_changes_only(self):
        bp = self.bmwpair
        bluez = FakeBluez(self.d, "48:23:35:E5:0C:FC")
        policy = bp.AgentPolicy()
        plog = bp.PairLog("48:23:35:E5:0C:FC", "test")
        policy.plog = plog
        policy.allow("48:23:35:E5:0C:FC")
        agent = bp.BluezAgent(policy, api=bluez.api())
        try:
            agent.open()
            bluez.emit({"Connected": True, "RSSI": -40})
            other = _types.SimpleNamespace(
                message_type=MT.SIGNAL, path="/org/bluez/hci0/dev_11_22_33_44_55_66",
                member="PropertiesChanged",
                body=["org.bluez.Device1", {"Connected": FakeVariant("b", True)}, []])
            for h in bluez.buses[0].handlers:
                h(other)
            self.assertEqual(agent.make_pairable(), [ADAPTER])
            self.assertEqual(agent.make_pairable(), [])
            self.assertEqual(agent.device_info("48:23:35:E5:0C:FC")["Name"], "OBDLink CX")
            self.assertNotIn("RSSI", agent.device_info("48:23:35:E5:0C:FC"))
        finally:
            agent.close()
        text = plog.text()
        self.assertIn("bluez: dongle Connected=True", text)
        self.assertNotIn("RSSI", text)
        self.assertNotIn("11:22:33:44:55:66", text)
        self.assertTrue(plog.has("bluez-connected"))

    def test_bond_state(self):
        bp = self.bmwpair
        mac = "48:23:35:E5:0C:FC"
        self.assertIsNone(bp.bond_state(mac, self.d))
        self.assertFalse(bp.is_bonded(mac, self.d))
        bluez = FakeBluez(self.d, mac)
        bluez.write_bond()
        st = bp.bond_state(mac, self.d)
        self.assertTrue(st["ltk"])
        self.assertTrue(bp.is_bonded(mac, self.d))
        self.assertIn("LE bond", bp.describe_bond(mac, self.d))
        text = bp.stored_device_report(mac, self.d)
        self.assertIn("Key=<redacted>", text)
        self.assertIn("Authenticated=1", text)
        self.assertNotIn(LTK_HEX, text)

    BTMON = """= Note: Linux version 6.1.0 (aarch64)                                     0.000000
> HCI Event: LE Meta Event (0x3e) plen 43                     #1 [hci0] 0.100000
      LE Advertising Report (0x02)
        Address: 62:A7:27:83:58:3E (Resolvable)
        RSSI: -80 dBm (0xb0)
< HCI Command: LE Create Connection (0x08|0x000d) plen 25     #2 [hci0] 0.200000
        Peer address: 48:23:35:E5:0C:FC (OUI 48-23-35)
> HCI Event: LE Meta Event (0x3e) plen 19                     #3 [hci0] 0.300000
      LE Connection Complete (0x01)
        Status: Success (0x00)
        Handle: 64
> ACL Data RX: Handle 64 flags 0x02 dlen 11                   #4 [hci0] 0.400000
      SMP: Pairing Response (0x02) len 6
        IO capability: DisplayOnly (0x00)
        Authentication requirement: Bonding, MITM, Legacy, No Keypresses (0x05)
< ACL Data TX: Handle 64 flags 0x00 dlen 21                   #5 [hci0] 0.500000
      SMP: Encryption Information (0x06) len 16
        Long term key: 00112233445566778899aabbccddeeff
        3f 2a 11 22 33 44 55 66 77 88 99 aa bb cc dd ee
> HCI Event: Number of Completed Packets (0x13) plen 5        #6 [hci0] 0.600000
        Num handles: 1
> HCI Event: Disconnect Complete (0x05) plen 4                #7 [hci0] 0.700000
        Status: Success (0x00)
        Handle: 64
        Reason: Remote User Terminated Connection (0x13)
"""

    def test_btmon_filtering(self):
        bp = self.bmwpair
        f = bp.filter_btmon(self.BTMON)
        self.assertNotIn("Advertising Report", f)
        self.assertNotIn("Number of Completed Packets", f)
        self.assertNotIn("00112233445566778899aabbccddeeff", f)
        self.assertIn("Long term key: <redacted>", f)
        self.assertNotIn("3f 2a 11", f)                    # hex dumps dropped
        h = bp.btmon_highlights(f)
        self.assertIn("SMP: Pairing Response", h)
        self.assertIn("Reason: Remote User Terminated Connection", h)
        self.assertIn("LE Connection Complete", h)
        self.assertNotIn("Note: Linux version", h)

    def test_reports_are_pruned(self):
        bp = self.bmwpair
        for i in range(13):
            plog = bp.PairLog("48:23:35:E5:0C:FC", "test")
            plog.started = 1_700_000_000 + i
            self.assertTrue(bp.save_report(self.d, plog, f"failure {i}", "probe", keep=10))
        names = bp.report_names(self.d)
        self.assertEqual(len(names), 10)
        self.assertIn("failure 12", read(os.path.join(self.d, names[0])))
        self.assertTrue(bp.to_syslog(["bmwobd test line"]) in (True, False))

    def test_capture_without_btmon(self):
        bp = self.bmwpair
        plog = bp.PairLog("48:23:35:E5:0C:FC", "test")
        saved = os.environ.get("PATH")
        os.environ["PATH"] = "/nonexistent"
        try:
            cap = bp.BtmonCapture(os.path.join(self.d, "x.btsnoop"), plog)
            self.assertFalse(cap.start())
        finally:
            os.environ["PATH"] = saved
        self.assertIn("no HCI capture: btmon isn't installed", plog.text())
        report = bp.save_report(self.d, plog, "failed", "", cap)
        self.assertIn("btmon isn't installed", read(report))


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
