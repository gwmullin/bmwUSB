#!/usr/bin/env python3
"""Tests for run/boardstats.py (board health recorder).
Run: python3 tests/test_boardstats.py

The sources read a fake /proc and /sys tree (boardstats.ROOT), so nothing
here depends on the machine running the tests."""

import gzip
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "run"))
import boardstats  # noqa: E402


class FakeTree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.old_root = boardstats.ROOT
        boardstats.ROOT = self.root

    def tearDown(self):
        boardstats.ROOT = self.old_root
        self.tmp.cleanup()

    def put(self, path, text):
        full = self.root + path
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)


class SourceTest(FakeTree):
    def test_cpu_usage_and_iowait(self):
        self.put("/proc/stat", "cpu  100 0 50 800 50 0 0 0 0 0\n"
                               "cpu0 50 0 25 400 25 0 0 0\ncpu1 50 0 25 400 25 0 0 0\n"
                               "procs_running 2\nprocs_blocked 1\n")
        cpu = boardstats.Cpu()
        self.assertTrue(cpu.probe())
        first = cpu.sample(None)
        self.assertEqual(first, {"procs_blocked": 1})
        # +100 user, +0 sys, +700 idle, +200 iowait on cpu; cpu1 fully busy
        self.put("/proc/stat", "cpu  200 0 50 1500 250 0 0 0 0 0\n"
                               "cpu0 50 0 25 1100 125 0 0 0\ncpu1 150 0 25 400 125 0 0 0\n"
                               "procs_running 1\nprocs_blocked 0\n")
        s = cpu.sample(5)
        self.assertAlmostEqual(s["cpu"], 10.0)
        self.assertAlmostEqual(s["iowait"], 20.0)
        self.assertAlmostEqual(s["cpu_user"], 10.0)
        self.assertAlmostEqual(s["cpu_max"], 50.0)
        self.assertEqual(s["procs_blocked"], 0)

    def test_disks_like_iostat(self):
        self.put("/sys/block/mmcblk0/device/x", "")
        self.put("/sys/block/mmcblk0boot0/device/x", "")
        self.put("/sys/block/loop0/x", "")
        line = "179 0 mmcblk0 {r} 0 {rs} {rms} {w} 0 {ws} {wms} 0 {ticks} 0\n"
        self.put("/proc/diskstats", line.format(r=0, rs=0, rms=0, w=0, ws=0, wms=0, ticks=0))
        d = boardstats.Disks()
        self.assertTrue(d.probe())
        self.assertEqual(list(d.devices), ["mmcblk0"])
        d.sample(None)
        # in 2 s: 10 reads (2048 sectors, 40 ms), 30 writes (20480 sectors, 560 ms), busy 1000 ms
        self.put("/proc/diskstats", line.format(r=10, rs=2048, rms=40, w=30, ws=20480, wms=560, ticks=1000))
        s = d.sample(2)
        self.assertAlmostEqual(s["io_mmcblk0_rd"], 2048 * 512 / 1e6 / 2)
        self.assertAlmostEqual(s["io_mmcblk0_wr"], 20480 * 512 / 1e6 / 2)
        self.assertAlmostEqual(s["io_mmcblk0_iops"], 20)
        self.assertAlmostEqual(s["io_mmcblk0_util"], 50)
        self.assertAlmostEqual(s["io_mmcblk0_await"], 15)

    def test_thermal_names(self):
        self.put("/sys/class/thermal/thermal_zone0/type", "soc-thermal\n")
        self.put("/sys/class/thermal/thermal_zone0/temp", "51234\n")
        self.put("/sys/class/thermal/thermal_zone1/type", "gpu-thermal\n")
        self.put("/sys/class/thermal/thermal_zone1/temp", "49000\n")
        self.put("/sys/class/thermal/thermal_zone2/type", "soc-thermal\n")
        self.put("/sys/class/thermal/thermal_zone2/temp", "52000\n")
        t = boardstats.Thermal()
        self.assertTrue(t.probe())
        self.assertEqual(t.sample(5), {"temp_soc": 51.234, "temp_gpu": 49.0, "temp_soc2": 52.0})

    def test_pressure(self):
        self.put("/proc/pressure/io", "some avg10=0 avg60=0 avg300=0 total=1000000\n"
                                      "full avg10=0 avg60=0 avg300=0 total=500000\n")
        ps = boardstats.Pressure()
        self.assertTrue(ps.probe())
        ps.sample(None)
        self.put("/proc/pressure/io", "some avg10=0 avg60=0 avg300=0 total=2000000\n"
                                      "full avg10=0 avg60=0 avg300=0 total=750000\n")
        s = ps.sample(5)        # 1 s of 5 stalled = 20 %
        self.assertAlmostEqual(s["psi_io"], 20)
        self.assertAlmostEqual(s["psi_io_full"], 5)

    def test_mpp_turns_accounting_on_and_back_off(self):
        self.put("/proc/mpp_service/load_interval", "0\n")
        self.put("/proc/mpp_service/load",
                 "fdf40000.rkvenc load:  12.34% utilization:   8.00%\n"
                 "fdf80200.rkvdec load:   0.00% utilization:   0.00%\n")
        m = boardstats.Mpp()
        self.assertTrue(m.probe())
        with open(self.root + "/proc/mpp_service/load_interval") as f:
            self.assertEqual(f.read(), "1000")
        self.assertEqual(m.sample(5), {"mpp_rkvenc_load": 12.34, "mpp_rkvenc_util": 8.0,
                                       "mpp_rkvdec_load": 0.0, "mpp_rkvdec_util": 0.0})
        m.close()
        with open(self.root + "/proc/mpp_service/load_interval") as f:
            self.assertEqual(f.read(), "0")

    def test_rga_parse(self):
        text = "num of scheduler = 2\n================= load ==================\n" \
               "scheduler[0]: rga3_core0\n\t load = 12%\n-----------------\n" \
               "scheduler[1]: rga2\n\t load = 0%\n"
        self.assertEqual(boardstats.Rga.parse(text), {"rga_rga3_core0": 12.0, "rga_rga2": 0.0})

    def test_devfreq(self):
        self.put("/sys/class/devfreq/fde60000.gpu/load", "37@400000000Hz\n")
        self.put("/sys/class/devfreq/fde60000.gpu/cur_freq", "400000000\n")
        self.put("/sys/class/devfreq/dmc/cur_freq", "1056000000\n")
        # an idle RK3566's video blocks read 100 %: only their clock is kept
        self.put("/sys/class/devfreq/fdf40000.rkvenc/load", "100@297000000Hz\n")
        self.put("/sys/class/devfreq/fdf40000.rkvenc/cur_freq", "297000000\n")
        d = boardstats.Devfreq()
        self.assertTrue(d.probe())
        self.assertEqual(d.sample(5), {"dvf_gpu_load": 37.0, "dvf_gpu_mhz": 400.0, "dvf_dmc_mhz": 1056.0,
                                       "dvf_rkvenc_mhz": 297.0})

    def test_ffmpeg_cpu(self):
        stat = "{pid} ({comm}) S 1 1 1 0 -1 0 0 0 0 0 {u} {s} 0 0 20 0 1 0 0 0 0\n"
        self.put("/proc/10/stat", stat.format(pid=10, comm="ffmpeg", u=100, s=0))
        self.put("/proc/11/stat", stat.format(pid=11, comm="python3", u=999, s=0))
        f = boardstats.Ffmpeg()
        f.sample(None)
        ticks = boardstats.CLK_TCK * boardstats.NCPU     # one second of every core
        self.put("/proc/10/stat", stat.format(pid=10, comm="ffmpeg", u=100 + ticks // 2, s=0))
        self.assertAlmostEqual(f.sample(1)["ffmpeg_cpu"], 100.0 * (ticks // 2) / ticks)

    def test_missing_sources_are_skipped(self):
        found = boardstats.find_sources(quiet=True)
        names = [type(s).__name__ for s in found]
        self.assertNotIn("Mpp", names)
        self.assertNotIn("Thermal", names)

    def test_one_broken_source_doesnt_stop_the_rest(self):
        class Broken:
            name = "broken"

            def sample(self, dt):
                raise RuntimeError("boom")
        self.put("/proc/loadavg", "0.5 0.4 0.3 1/100 1\n")
        out = boardstats.take_sample([Broken(), boardstats.Load()], 5)
        self.assertEqual(out, {"load1": 0.5, "load5": 0.4, "load15": 0.3})


class DescribeTest(unittest.TestCase):
    def test_groups_and_labels(self):
        d = boardstats.describe
        self.assertEqual(d("io_mmcblk0_await"), {"group": "disk_await", "label": "mmcblk0", "unit": "ms"})
        self.assertEqual(d("mpp_rkvenc_util")["group"], "encoder")
        self.assertEqual(d("mpp_vepu_load")["group"], "encoder")
        self.assertEqual(d("ffmpeg_cpu")["group"], "encoder")
        self.assertEqual(d("mpp_rkvdec_util")["group"], "accel")
        self.assertEqual(d("mpp_jpegd_load")["group"], "accel")
        self.assertEqual(d("temp_soc"), {"group": "temp", "label": "SoC", "unit": "°C"})
        self.assertEqual(d("mpp_rkvenc_util")["label"], "Encoder (rkvenc) busy (MPP)")
        self.assertEqual(d("dvf_dmc_load")["label"], "Memory bus (dmc) load")
        self.assertEqual(d("df_root")["label"], "/ (root)")
        self.assertEqual(d("cpu")["unit"], "%")
        groups = {g for g, _, _ in boardstats.GROUPS}
        for col in boardstats.FakeBoard().sample(0):
            self.assertIn(d(col)["group"], groups, col)
            self.assertNotEqual(d(col)["group"], "status", col) if col != "usb_host" else None


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "hist")
        self.live = os.path.join(self.tmp.name, "live", "live.json")

    def tearDown(self):
        self.tmp.cleanup()

    def recorder(self, **kw):
        kw.setdefault("flush_s", 3600)
        return boardstats.Recorder(self.dir, self.live, 5, **kw)

    def test_flush_and_query_back(self):
        now = time.time()
        rec = self.recorder()
        for i in range(10):
            rec.add(now - 50 + i * 5, {"cpu": float(i), "load1": 0.5})
        self.assertEqual(os.listdir(self.dir), [])          # nothing written before a flush
        rec.flush()
        # the history answer joins disk and live without doubling up
        out = boardstats.query(self.dir, self.live, minutes=5, now=now)
        self.assertEqual(out["columns"], ["t", "cpu", "load1"])
        self.assertEqual(len(out["samples"]), 10)
        self.assertTrue(out["running"])
        self.assertEqual(out["meta"]["cpu"]["group"], "cpu")
        # and the live answer has just what's newer than "since"
        live = boardstats.query(self.dir, self.live, since=now - 12, now=now)
        self.assertEqual([r[1] for r in live["samples"]], [8.0, 9.0])

    def test_columns_changing_mid_day(self):
        now = time.time()
        rec = self.recorder()
        rec.add(now - 20, {"cpu": 1.0})
        rec.add(now - 15, {"cpu": 2.0, "temp_soc": 50.0})
        rec.flush()
        os.unlink(self.live)
        out = boardstats.query(self.dir, self.live, minutes=5, now=now)
        self.assertEqual(out["columns"], ["t", "cpu", "temp_soc"])
        self.assertEqual([r[1:] for r in out["samples"]], [[1.0, None], [2.0, 50.0]])
        self.assertFalse(out["running"])

    def test_downsampling(self):
        now = time.time()
        rec = self.recorder()
        for i in range(720):            # an hour
            rec.add(now - 3600 + i * 5, {"cpu": float(i % 2) * 10})
        rec.flush()
        out = boardstats.query(self.dir, self.live, minutes=60, points=60, now=now)
        self.assertEqual(out["step"], 60)
        self.assertLessEqual(len(out["samples"]), 61)
        for row in out["samples"][1:-1]:
            self.assertAlmostEqual(row[1], 5.0)

    def test_torn_line_is_skipped(self):
        now = time.time()
        rec = self.recorder()
        rec.add(now - 10, {"cpu": 1.0})
        rec.flush()
        with open(os.path.join(self.dir, boardstats.day_of(now) + ".csv"), "a") as f:
            f.write("17654")
        os.unlink(self.live)
        out = boardstats.query(self.dir, self.live, minutes=5, now=now)
        self.assertEqual(len(out["samples"]), 1)

    def test_old_days_compressed_and_pruned(self):
        os.makedirs(self.dir)
        day = 86400
        for age in (1, 3, 10):
            name = boardstats.day_of(time.time() - age * day) + ".csv"
            with open(os.path.join(self.dir, name), "w") as f:
                f.write(f"t,cpu\n{int(time.time() - age * day)},5\n")
        self.recorder(keep_days=7)
        names = sorted(os.listdir(self.dir))
        self.assertEqual(len(names), 2)
        self.assertTrue(all(n.endswith(".csv.gz") for n in names))
        with gzip.open(os.path.join(self.dir, names[-1]), "rt") as f:
            self.assertTrue(f.read().startswith("t,cpu"))
        # compressed days read back
        out = boardstats.query(self.dir, self.live, minutes=2 * 24 * 60)
        self.assertEqual(len(out["samples"]), 1)

    def test_size_cap(self):
        os.makedirs(self.dir)
        for age in (1, 2, 3):
            name = boardstats.day_of(time.time() - age * 86400) + ".csv.gz"
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"\0" * 600_000)
        self.recorder(max_mb=1.3)
        self.assertEqual(len(os.listdir(self.dir)), 2)

    def test_live_file_window(self):
        now = time.time()
        rec = self.recorder()
        for i in range(400):
            rec.add(now - 2000 + i * 5, {"cpu": 1.0})
        with open(self.live) as f:
            data = json.load(f)
        self.assertLessEqual(data["samples"][-1][0] - data["samples"][0][0], boardstats.LIVE_SECONDS)
        self.assertEqual(data["columns"], ["t", "cpu"])

    def test_live_every_second_recorded_every_five(self):
        now = time.time()
        rec = self.recorder(live_interval=1)
        for i in range(30):             # 30 s of 1-s samples: cpu 0..29
            rec.add(now - 30 + i, {"cpu": float(i), "usb_host": 1 if i == 12 else 0})
        rec.flush()
        # 6 rows on disk, each the average of 5 samples; the car's 1 s is kept
        with open(os.path.join(self.dir, boardstats.day_of(now) + ".csv")) as f:
            lines = f.read().split()
        self.assertEqual(lines[0], "t,cpu,usb_host")
        self.assertEqual([ln.split(",")[1:] for ln in lines[1:]],
                         [["2", "0"], ["7", "0"], ["12", "1"], ["17", "0"], ["22", "0"], ["27", "0"]])
        # history answers have the rows (from disk and the live file, once each)
        out = boardstats.query(self.dir, self.live, minutes=5, now=now)
        self.assertEqual([r[1] for r in out["samples"]], [2, 7, 12, 17, 22, 27])
        self.assertEqual((out["interval"], out["record_interval"], out["live_interval"]), (5, 5, 1))
        # live answers have every sample, at 1 s
        live = boardstats.query(self.dir, self.live, since=now - 4.5, now=now)
        self.assertEqual([r[1] for r in live["samples"]], [26, 27, 28, 29])
        self.assertEqual(live["interval"], 1)

    def test_row_not_mixed_across_a_pause(self):
        now = time.time()
        rec = self.recorder(live_interval=1)
        for t in (0, 1, 2, 60, 61, 62, 63, 64):
            rec.add(now - 100 + t, {"cpu": float(t)})
        self.assertEqual([round(v["cpu"]) for _, v in rec.pending], [1, 62])

    def test_combine(self):
        row = boardstats.combine([{"cpu": 10.0, "throttled": 1}, {"cpu": 20.0, "throttled": 4, "temp_soc": 50.0},
                                  {"cpu": None, "throttled": 0}])
        self.assertEqual(row, {"cpu": 15.0, "throttled": 5, "temp_soc": 50.0})


class LiveTableTest(unittest.TestCase):
    def test_columns_follow_the_samples(self):
        tab = boardstats.LiveTable(10, 1)
        tab.add(100.04, {"a": 1.234})
        tab.add(101, {"a": 2.0, "b": 3.0})
        self.assertEqual(tab.columns(), ["t", "a", "b"])
        self.assertEqual(json.loads(tab.json()), [[100.0, 1.23, None], [101, 2.0, 3.0]])
        for t in range(102, 115):           # "a" stops; once it's out of the window it goes
            tab.add(t, {"b": 1.0})
        self.assertEqual(tab.columns(), ["t", "b"])
        self.assertEqual(json.loads(tab.json())[-1], [114, 1.0])


class SlowSourceTest(unittest.TestCase):
    def test_slow_source_repeats_between_reads(self):
        class Slow:
            name, slow = "slow", True
            calls = 0

            def sample(self, dt):
                Slow.calls += 1
                return {"core_v": float(Slow.calls)}
        src, cache = Slow(), {}
        values = [boardstats.take_sample([src], 1, cache, slow_due=i % 5 == 0)["core_v"] for i in range(10)]
        self.assertEqual(values, [1, 1, 1, 1, 1, 2, 2, 2, 2, 2])


class WebTest(unittest.TestCase):
    def test_bad_queries(self):
        with tempfile.TemporaryDirectory() as d:
            for qs in ("minutes=0", "minutes=abc", "points=1&minutes=5", "foo=1", "since=-1"):
                with self.assertRaises(ValueError, msg=qs):
                    boardstats.web(qs, d, os.path.join(d, "live.json"))
            out = boardstats.web("minutes=180&points=600", d, os.path.join(d, "live.json"))
            self.assertEqual(out["samples"], [])
            self.assertFalse(out["running"])


if __name__ == "__main__":
    unittest.main()
