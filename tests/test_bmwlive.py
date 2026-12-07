#!/usr/bin/env python3
"""Tests for run/bmwlive.py.  Run: python3 tests/test_bmwlive.py

The end-to-end test drives tools/bmw_fake_recorder.py in its car-like mode
and needs ffmpeg with libx264/libx265; it's skipped otherwise."""

import argparse
import datetime
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "run"))
import bmwcam  # noqa: E402
import bmwlive  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg")) and {"libx264", "libx265"} <= bmwcam.ffmpeg_caps()["encoders"]


def box(typ, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def fake_fmp4(fragments, finished):
    data = box(b"ftyp", b"isom" + b"\0" * 8) + box(b"moov", box(b"mvhd", b"\0" * 100))
    for i in range(fragments):
        data += box(b"moof", b"\0" * 16) + box(b"mdat", bytes([i]) * 64)
    if finished:
        data += box(b"mfra", box(b"tfra", b"\0" * 8) + box(b"mfro", b"\0" * 8))
    return data


class CopyTest(unittest.TestCase):
    def test_copies_whole_boxes_only(self):
        with tempfile.TemporaryDirectory() as d:
            src, spool = os.path.join(d, "src.mp4"), os.path.join(d, "spool.mp4")
            full = fake_fmp4(3, finished=True)
            # the car has written part of the third fragment's mdat
            cut = full.index(b"\x02" * 64) + 10
            with open(src, "wb") as f:
                f.write(full[:cut])
            added, finished = bmwlive.copy_new_boxes(src, spool)
            self.assertFalse(finished)
            spooled = open(spool, "rb").read()
            self.assertTrue(full.startswith(spooled))
            self.assertEqual(spooled[-64:], b"\x01" * 64)       # ends after fragment 2
            self.assertEqual(added, len(spooled))
            # nothing new
            self.assertEqual(bmwlive.copy_new_boxes(src, spool), (0, False))
            # the rest lands, including mfra
            with open(src, "wb") as f:
                f.write(full)
            added, finished = bmwlive.copy_new_boxes(src, spool)
            self.assertTrue(finished)
            self.assertEqual(open(spool, "rb").read(), full)
            self.assertTrue(bmwlive.ends_with_mfra(spool))
            # a later poll still reports it finished
            self.assertEqual(bmwlive.copy_new_boxes(src, spool), (0, True))

    def test_shrunk_source(self):
        with tempfile.TemporaryDirectory() as d:
            src, spool = os.path.join(d, "src.mp4"), os.path.join(d, "spool.mp4")
            with open(src, "wb") as f:
                f.write(fake_fmp4(2, False))
            bmwlive.copy_new_boxes(src, spool)
            with open(src, "wb") as f:
                f.write(b"x")
            with self.assertRaises(RuntimeError):
                bmwlive.copy_new_boxes(src, spool)


class RecordingTest(unittest.TestCase):
    def test_spool_finish_stall_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            drive, root = os.path.join(d, "drive"), os.path.join(d, "live")
            os.makedirs(drive)
            names = {c: f"2026-12-01_14-18-45_Manual_Camera_{c}.mp4" for c in ("Front", "Rear")}
            with open(os.path.join(drive, names["Front"]), "wb") as f:
                f.write(fake_fmp4(2, finished=True))
            with open(os.path.join(drive, names["Rear"]), "wb") as f:
                f.write(fake_fmp4(2, finished=False))
            s = bmwcam.group_clips(bmwcam.find_clips([drive]))[0]
            rec = bmwlive.Recording(root, "2026-12-01_14-18-45_Manual")
            self.assertTrue(rec.update(s, stall_s=60))          # cameras added
            self.assertTrue(rec.is_done("Front"))
            self.assertFalse(rec.is_done("Rear"))
            self.assertFalse(rec.all_done())
            # Rear never gets its mfra (power cut): it stalls
            rec.last_growth["Rear"] -= 120
            self.assertFalse(rec.update(s, stall_s=60))
            self.assertTrue(rec.all_done())
            self.assertIn("stopped growing", open(rec.done_marker("Rear")).read())
            # compose-list sees the lock while we hold it
            self.assertTrue(bmwcam.live_busy(root, s))
            rec.close(remove=False)
            self.assertFalse(bmwcam.live_busy(root, s))
            # after a restart the spools are picked up again
            rec2 = bmwlive.Recording(root, "2026-12-01_14-18-45_Manual")
            self.assertEqual(sorted(rec2.clips), ["Front", "Rear"])
            self.assertTrue(rec2.all_done())
            rec2.close(remove=True)
            self.assertFalse(os.path.exists(os.path.join(root, "2026-12-01_14-18-45_Manual")))


class TemperatureTest(unittest.TestCase):
    def test_pause_and_resume(self):
        enc = bmwlive.Encoder.__new__(bmwlive.Encoder)      # no ffmpeg needed
        enc.hot = False
        enc.rec = type("R", (), {"key": "k"})()
        temps = iter([70, 81, 78, 74])
        orig = bmwlive.board_temp
        bmwlive.board_temp = lambda: next(temps)
        os.environ["BMW_LIVE_MAX_TEMP"] = "80"
        try:
            self.assertEqual([enc.cool_enough() for _ in range(4)], [True, False, False, True])
        finally:
            bmwlive.board_temp = orig
            del os.environ["BMW_LIVE_MAX_TEMP"]


class SnapshotSkipTest(unittest.TestCase):
    """No snapshot while the USB gadget hasn't written anything."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        os.makedirs(os.path.join(d, "cam"))
        os.environ["BMW_COMPOSE_ALLOW_SOFTWARE"] = "true"
        self.gadget_io = bmwlive.bmw_probe.gadget_io
        self.written = 0
        bmwlive.bmw_probe.gadget_io = lambda: (self.written, 0)
        args = argparse.Namespace(root=os.path.join(d, "live"), dir=os.path.join(d, "cam"), image=None,
                                  composed_root=os.path.join(d, "composed"), accel="software",
                                  interval=5.0, once=False, duration=None, plain=True)
        self.live = bmwlive.Live(args)
        self.live.watch_gadget = True
        self.snapshots = 0
        acquire = self.live.source.acquire

        def counting_acquire():
            self.snapshots += 1
            return acquire()
        self.live.source.acquire = counting_acquire

    def tearDown(self):
        bmwlive.bmw_probe.gadget_io = self.gadget_io
        del os.environ["BMW_COMPOSE_ALLOW_SOFTWARE"]
        self.live.lockf.close()
        self.tmp.cleanup()

    def test_skips_until_the_car_writes(self):
        self.live.poll()
        self.live.poll()
        self.live.poll()
        self.assertEqual(self.snapshots, 1)         # the first poll always looks
        self.written += 4096
        self.live.poll()
        self.live.poll()
        self.assertEqual(self.snapshots, 2)
        self.live.last_snapshot -= bmwlive.IDLE_SNAPSHOT_SECONDS + 1
        self.live.poll()
        self.assertEqual(self.snapshots, 3)         # the safety-net snapshot

    def test_unknown_counter_always_snapshots(self):
        bmwlive.bmw_probe.gadget_io = lambda: (None, None)
        for _ in range(3):
            self.live.poll()
        self.assertEqual(self.snapshots, 3)

    def test_failed_snapshot_is_retried(self):
        self.live.poll()
        self.written += 1
        self.live.source.acquire = lambda: (_ for _ in ()).throw(RuntimeError("mount failed"))
        with self.assertRaises(RuntimeError):
            self.live.poll()
        self.assertNotEqual(self.live.gadget_written, self.written)   # next poll tries again


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg with libx264/libx265")
class ClockTest(unittest.TestCase):
    """sync_clock() with fake-hwclock/date stubbed out."""

    def setUp(self):
        self.calls = []
        self.which = shutil.which
        self.d = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.d.name, "fake-hwclock.data")

    def tearDown(self):
        bmwlive.shutil.which = self.which
        self.d.cleanup()

    def run_stub(self, rc=0):
        def run(cmd, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, rc, stdout="")
        return run

    def test_resets_fake_hwclock(self):
        bmwlive.shutil.which = lambda name: "/sbin/fake-hwclock"
        start = datetime.datetime(2020, 5, 6, 7, 8, 9)       # far in the past
        off = bmwlive.sync_clock(start, tolerance=30, data_file=self.data, run=self.run_stub())
        self.assertLess(off, 0)
        self.assertEqual(self.calls, [["fake-hwclock", "load", "force"]])
        utc = datetime.datetime.fromtimestamp(start.timestamp(), datetime.timezone.utc)
        self.assertEqual(open(self.data).read(), utc.strftime("%Y-%m-%d %H:%M:%S") + "\n")

    def test_date_without_fake_hwclock(self):
        bmwlive.shutil.which = lambda name: None
        start = datetime.datetime.now() + datetime.timedelta(hours=2)
        off = bmwlive.sync_clock(start, tolerance=30, data_file=self.data, run=self.run_stub())
        self.assertGreater(off, 7000)
        self.assertEqual(self.calls, [["date", "-s", f"@{int(start.timestamp())}"]])
        self.assertFalse(os.path.exists(self.data))

    def test_leaves_a_close_clock_alone(self):
        start = datetime.datetime.now() - datetime.timedelta(seconds=10)
        self.assertEqual(bmwlive.sync_clock(start, tolerance=30, data_file=self.data,
                                            run=self.run_stub()), 0)
        self.assertEqual(self.calls, [])

    def test_failure_is_logged_not_raised(self):
        bmwlive.shutil.which = lambda name: None
        start = datetime.datetime(2020, 5, 6, 7, 8, 9)
        self.assertEqual(bmwlive.sync_clock(start, tolerance=30, data_file=self.data,
                                            run=self.run_stub(rc=1)), 0)


class SaveClockTest(unittest.TestCase):
    """save_clock() keeps fake-hwclock's saved time current."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.real = os.path.join(self.d.name, "real.data")
        self.data = os.path.join(self.d.name, "fake-hwclock.data")
        os.symlink(self.real, self.data)        # like /etc -> /mutable/etc

    def tearDown(self):
        self.d.cleanup()

    def write(self, stamp):
        with open(self.real, "w") as f:
            f.write(stamp + "\n")

    def read(self):
        return open(self.real).read()

    def test_advances_saved_time_through_symlink(self):
        self.write("2026-12-06 22:19:09")
        now = datetime.datetime(2026, 12, 6, 22, 27, 10, tzinfo=datetime.timezone.utc).timestamp()
        self.assertTrue(bmwlive.save_clock(self.data, now=now))
        self.assertEqual(self.read(), "2026-12-06 22:27:10\n")
        self.assertTrue(os.path.islink(self.data))
        self.assertEqual(sorted(os.listdir(self.d.name)), ["fake-hwclock.data", "real.data"])

    def test_never_moves_saved_time_back(self):
        self.write("2026-12-06 22:19:09")
        now = datetime.datetime(2026, 12, 6, 22, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        self.assertFalse(bmwlive.save_clock(self.data, now=now))
        self.assertEqual(self.read(), "2026-12-06 22:19:09\n")

    def test_writes_when_missing_or_garbled(self):
        now = datetime.datetime(2026, 12, 6, 22, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        self.assertTrue(bmwlive.save_clock(self.data, now=now))
        self.assertEqual(self.read(), "2026-12-06 22:00:00\n")
        self.write("garbage")
        self.assertTrue(bmwlive.save_clock(self.data, now=now))
        self.assertEqual(self.read(), "2026-12-06 22:00:00\n")

    def test_unwritable_is_logged_not_raised(self):
        self.assertFalse(bmwlive.save_clock(os.path.join(self.d.name, "no", "such", "file")))


class EndToEndTest(unittest.TestCase):
    """A car-like recording, written in bursts, is composed while it's written."""

    def test_live_compose(self):
        env = dict(os.environ, BMW_COMPOSE_ALLOW_SOFTWARE="true", BMW_COMPOSE_TILE="160x90",
                   BMW_LIVE_STALL_SECONDS="8")
        with tempfile.TemporaryDirectory() as d:
            cam, live, composed = (os.path.join(d, x) for x in ("cam", "live", "composed"))
            os.makedirs(cam)
            daemon = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "..", "run", "bmwlive.py"),
                                       "--root", live, "run", "--dir", cam, "--composed-root", composed,
                                       "--interval", "1", "--once", "--duration", "120"],
                                      env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                time.sleep(1.5)
                subprocess.run([sys.executable, "-I", os.path.join(HERE, "..", "tools", "bmw_fake_recorder.py"),
                                cam, "--mode", "car", "--segment", "8", "--segments", "1", "--size", "320x180",
                                "--chunks", "2", "--skew", "0.2"], check=True, capture_output=True)
                finished = time.monotonic()
                out, _ = daemon.communicate(timeout=90)
            finally:
                if daemon.poll() is None:
                    daemon.kill()
            self.assertEqual(daemon.returncode, 0, out)
            self.assertLess(time.monotonic() - finished, 30, out)
            found = [os.path.join(dp, f) for dp, _, fs in os.walk(composed) for f in fs if f.endswith(".mp4")]
            self.assertEqual(len(found), 1, out)
            r = bmwcam.inspect_mp4(found[0])
            self.assertTrue(r["complete"])
            self.assertAlmostEqual(r["duration_s"], 8.0, delta=0.5)
            self.assertEqual(os.listdir(live), [".lock"])        # spools cleaned up
            # every camera went in whole, so BMW_DELETE_RAW deletes all the raw files
            rel = os.path.relpath(found[0], composed)
            self.assertEqual(sorted(bmwcam.read_sources(composed, rel)), ["Front", "Left", "Rear", "Right"])
            raws = bmwcam.find_clips([cam])
            self.assertEqual(len(raws), 4)
            subprocess.run([sys.executable, "-I", os.path.join(HERE, "..", "run", "bmwcam.py"), "prune-raw",
                            "--root", cam, "--composed-root", composed, "--live-root", live],
                           env=env, check=True, capture_output=True)
            self.assertEqual(bmwcam.find_clips([cam]), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
