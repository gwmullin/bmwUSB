#!/usr/bin/env python3
"""Unit tests for run/bmwcam.py.  Run: python3 tests/test_bmwcam.py

Tests marked 'ffmpeg' are skipped when ffmpeg/libx265 aren't installed."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "run"))
import bmwcam  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") and "libx265" in bmwcam.ffmpeg_caps()["encoders"]


def info(w=1920, h=1080, fps=30.0, dur=10.0, audio=False):
    return {"width": w, "height": h, "fps": fps, "duration": dur, "codec": "h264", "has_audio": audio}


class ParseTest(unittest.TestCase):
    def test_basic(self):
        c = bmwcam.parse_clip("/x/2026-10-07_08-27-18_Manual_Camera_Left.mp4")
        self.assertEqual((c.stamp, c.event_type, c.camera), ("2026-10-07_08-27-18", "Manual", "Left"))
        self.assertEqual(c.start.hour, 8)

    def test_type_with_underscore_and_case(self):
        c = bmwcam.parse_clip("2026-10-07_08-27-18_Theft_Attempt_camera_REAR.MP4")
        self.assertEqual((c.event_type, c.camera), ("Theft_Attempt", "Rear"))

    def test_rejects(self):
        for name in ("2026-10-07_08-27-18_Manual_Camera_Top.mp4", "2026-13-07_08-27-18_Manual_Camera_Left.mp4",
                     "2026-10-07_08-27-18_Camera_Left.mp4", "clip.mp4", "2026-10-07_08-27-18_Manual_Camera_Left.mov"):
            self.assertIsNone(bmwcam.parse_clip(name), name)


class GroupTest(unittest.TestCase):
    def clips(self, *names):
        return [bmwcam.parse_clip(n) for n in names]

    def test_grouping(self):
        sets = bmwcam.group_clips(self.clips(
            "2026-10-07_08-27-18_Manual_Camera_Front.mp4",
            "2026-10-07_08-27-19_Manual_Camera_Rear.mp4",       # 1 s skew, same set
            "2026-10-07_08-27-18_Accident_Camera_Front.mp4",    # different type
            "2026-10-07_08-28-18_Manual_Camera_Front.mp4",      # next recording
            "2026-10-07_08-28-19_Manual_Camera_Front.mp4",      # same camera again -> new set
        ), tolerance=2)
        self.assertEqual([(s.event_type, s.cameras) for s in sets],
                         [("Accident", ["Front"]), ("Manual", ["Front", "Rear"]),
                          ("Manual", ["Front"]), ("Manual", ["Front"])])
        self.assertEqual(sets[1].offset("Rear"), 1.0)
        self.assertEqual(sets[1].output_relpath(),
                         "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4")


class CommandTest(unittest.TestCase):
    def setUp(self):
        for k in list(os.environ):
            if k.startswith("BMW_"):
                del os.environ[k]

    def build(self, cams, accel="software", infos=None):
        s = bmwcam.group_clips([bmwcam.parse_clip(f"2026-10-07_08-27-18_Manual_Camera_{c}.mp4") for c in cams])[0]
        infos = infos or {c: info() for c in cams}
        cmd = bmwcam.build_command(s, infos, "out.mp4", accel)
        return cmd, cmd[cmd.index("-filter_complex") + 1]

    def test_quad_software(self):
        cmd, fg = self.build(bmwcam.CAMERAS)
        self.assertIn("xstack=inputs=4", fg)
        self.assertIn("scale=960:540", fg)
        self.assertIn("libx265", cmd)
        self.assertIn("hvc1", cmd)

    def test_three_has_black_tile(self):
        _, fg = self.build(["Front", "Rear", "Left"])
        self.assertIn("color=c=black:s=960x540", fg)
        self.assertIn("xstack=inputs=4", fg)

    def test_two_and_one(self):
        _, fg = self.build(["Front", "Left"])
        self.assertIn("hstack=inputs=2", fg)
        _, fg = self.build(["Rear"])
        self.assertTrue(fg.endswith("[vout]"))
        self.assertNotIn("stack", fg)

    def test_rkmpp(self):
        cmd, fg = self.build(bmwcam.CAMERAS, accel="rkmpp")
        self.assertEqual(cmd.count("-hwaccel"), 4)
        self.assertIn("scale_rkrga=w=960:h=540:format=nv12,hwdownload,format=nv12", fg)
        self.assertIn("hevc_rkmpp", cmd)

    def test_aspect_padding_and_audio(self):
        infos = {c: info() for c in bmwcam.CAMERAS}
        infos["Left"] = info(640, 480)
        infos["Rear"] = info(audio=True)
        cmd, fg = self.build(bmwcam.CAMERAS, infos=infos)
        self.assertIn("scale=720:540,pad=960:540", fg)
        self.assertIn("[1:a:0]asetpts=PTS-STARTPTS[aout]", fg)
        self.assertIn("[aout]", cmd)

    def test_audio_delayed_with_its_camera(self):
        clips = [bmwcam.parse_clip("2026-10-07_08-27-18_Manual_Camera_Front.mp4"),
                 bmwcam.parse_clip("2026-10-07_08-27-19_Manual_Camera_Rear.mp4")]
        s = bmwcam.group_clips(clips, tolerance=2)[0]
        infos = {"Front": info(), "Rear": info(audio=True)}
        fg = bmwcam.build_command(s, infos, "out.mp4", "software")
        fg = fg[fg.index("-filter_complex") + 1]
        self.assertIn("tpad=start_duration=1.000", fg)
        self.assertIn("[1:a:0]asetpts=PTS-STARTPTS,adelay=delays=1000:all=1[aout]", fg)

    def test_single_camera_with_audio(self):
        cmd, fg = self.build(["Rear"], infos={"Rear": info(audio=True)})
        self.assertIn("[vout];[0:a:0]", fg)

    def test_timeout(self):
        s = bmwcam.group_clips([bmwcam.parse_clip("2026-10-07_08-27-18_Manual_Camera_Front.mp4")])[0]
        self.assertEqual(bmwcam.compose_timeout(s, {"Front": info(dur=10)}), 300)
        self.assertEqual(bmwcam.compose_timeout(s, {"Front": info(dur=60)}), 600)
        os.environ["BMW_COMPOSE_TIMEOUT"] = "42"
        self.assertEqual(bmwcam.compose_timeout(s, {"Front": info(dur=60)}), 42)

    def test_validate_settings(self):
        bmwcam.validate_settings()
        for name, value in (("BMW_COMPOSE_TILE", "960"), ("BMW_GROUP_TOLERANCE", "two"),
                            ("BMW_COMPOSE_LAYOUT", "Front;Rear")):
            os.environ[name] = value
            with self.assertRaises(ValueError, msg=name):
                bmwcam.validate_settings()
            del os.environ[name]

    def test_layout_validation(self):
        os.environ["BMW_COMPOSE_LAYOUT"] = "Front,Front;Left,Right"
        with self.assertRaises(ValueError):
            bmwcam.parse_layout()


class InspectTest(unittest.TestCase):
    def box(self, typ, payload=b"", size=None):
        import struct
        return struct.pack(">I4s", size if size is not None else 8 + len(payload), typ) + payload

    def test_open_mdat_and_prealloc(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(self.box(b"ftyp", b"isom" + b"\0" * 8) + self.box(b"mdat", b"x" * 100, size=0))
        try:
            r = bmwcam.inspect_mp4(f.name)
            self.assertTrue(r["mdat_open"])
            self.assertFalse(r["moov"])
            self.assertFalse(r["complete"])
            self.assertEqual(r["brand"], "isom")
        finally:
            os.unlink(f.name)
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(self.box(b"ftyp", b"isom" + b"\0" * 8) + b"\0" * 8192)
        try:
            r = bmwcam.inspect_mp4(f.name)
            self.assertTrue(r["tail_zero"])
        finally:
            os.unlink(f.name)

    def test_malformed_moov(self):
        # mvhd claims version 1 but is too short to hold the fields
        moov = self.box(b"moov", self.box(b"mvhd", b"\x01"))
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(self.box(b"ftyp", b"isom" + b"\0" * 8) + self.box(b"mdat", b"x" * 64) + moov)
        try:
            r = bmwcam.inspect_mp4(f.name)
            self.assertFalse(r["complete"])
            self.assertTrue(r["truncated"])
        finally:
            os.unlink(f.name)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg")
    def test_real_file_and_truncation(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=2",
                            "-c:v", "libx264", "-preset", "ultrafast", p], check=True)
            r = bmwcam.inspect_mp4(p)
            self.assertTrue(r["complete"])
            self.assertEqual(r["tracks"][0]["width"], 320)
            self.assertEqual(r["tracks"][0]["fps"], 25.0)
            with open(p, "r+b") as f:
                f.truncate(os.path.getsize(p) // 2)
            r = bmwcam.inspect_mp4(p)
            self.assertFalse(r["complete"])
            self.assertTrue(r["truncated"])


class WebListTest(unittest.TestCase):
    @staticmethod
    def mp4(seconds, comment=None):
        """Smallest file inspect_mp4 accepts as complete: ftyp, mdat, moov/mvhd
        (plus the comment metadata ffmpeg writes, if given)."""
        import struct

        def box(typ, payload):
            return struct.pack(">I4s", 8 + len(payload), typ) + payload
        mvhd = box(b"mvhd", b"\0" * 12 + struct.pack(">II", 1000, int(seconds * 1000)) + b"\0" * 80)
        udta = b""
        if comment:
            data = box(b"data", b"\0\0\0\1\0\0\0\0" + comment.encode())
            udta = box(b"udta", box(b"meta", b"\0" * 4 + box(b"ilst", box(b"\xa9cmt", data))))
        return box(b"ftyp", b"isom" + b"\0" * 8) + box(b"mdat", b"x" * 16) + box(b"moov", mvhd + udta)

    def test_read_composite_layout(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.mp4")
            for comment, want in (
                    ("Dashcam USB composite; cameras=Front,Rear,Right; layout=Front,Rear,Left,Right",
                     ["Front", "Rear", None, "Right"]),
                    ("Dashcam USB composite; cameras=Rear,Front; layout=Front,Rear; burnin=speed,rpm",
                     ["Front", "Rear"]),
                    ("Dashcam USB composite; cameras=Front; layout=Front", ["Front"]),
                    ("Dashcam USB composite; cameras=Front,Rear,Left; layout=Front,Rear,Left", None),
                    ("something else", None),
                    (None, None)):
                with open(path, "wb") as f:
                    f.write(self.mp4(10, comment))
                self.assertEqual(bmwcam.read_composite_layout(path), want, comment)
            self.assertIsNone(bmwcam.read_composite_layout(os.path.join(d, "missing.mp4")))

    def test_weblist(self):
        import io
        import json
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as d:
            root, store, composed = (os.path.join(d, x) for x in ("TeslaCam", "store", "composed"))
            day = os.path.join(root, "BMWClips/Manual/2026-10-07")
            os.makedirs(day)
            os.makedirs(store)
            for name, secs in (("2026-10-07_08-27-18_Manual_Camera_Front.mp4", 30),
                               ("2026-10-07_08-27-19_Manual_Camera_Rear.mp4", 30)):
                with open(os.path.join(store, name), "wb") as f:
                    f.write(self.mp4(secs))
                os.symlink(os.path.join(store, name), os.path.join(day, name))
            # link into a snapshot that no longer exists
            os.symlink(os.path.join(store, "gone.mp4"),
                       os.path.join(day, "2026-10-07_09-00-00_Manual_Camera_Left.mp4"))
            comp = os.path.join(composed, "BMWComposed/Manual/2026-10-07")
            os.makedirs(comp)
            open(os.path.join(comp, "2026-10-07_08-27-18_Manual_Composite.mp4"), "w").close()
            # composite whose raw clips have been deleted
            with open(os.path.join(comp, "2026-10-06_10-00-00_Manual_Composite.mp4"), "wb") as f:
                f.write(self.mp4(90, "Dashcam USB composite; cameras=Front,Rear; layout=Rear,Front"))
            with open(os.path.join(composed, ".uploaded"), "w") as f:
                f.write("BMWComposed/Manual/2026-10-07/2026-10-06_10-00-00_Manual_Composite.mp4\n")
            cache = os.path.join(d, "cache.json")
            for _ in range(2):      # second run is served from the cache
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bmwcam.main(["weblist", "--root", root, "--composed-root", composed, "--cache", cache])
                self.assertEqual(rc, 0)
                recs = json.loads(buf.getvalue())["recordings"]
                self.assertEqual(len(recs), 2)
                orphan, r = recs
                self.assertEqual((orphan["stamp"], orphan["cameras"], orphan["duration"], orphan["composite_uploaded"]),
                                 ("2026-10-06_10-00-00", [], 90.0, True))
                self.assertEqual(orphan["composite_layout"], ["Rear", "Front"])     # from the file
                self.assertEqual((r["stamp"], r["type"], r["cameras"]), ("2026-10-07_08-27-18", "Manual", ["Front", "Rear"]))
                self.assertEqual(r["files"]["Rear"], "BMWClips/Manual/2026-10-07/2026-10-07_08-27-19_Manual_Camera_Rear.mp4")
                self.assertEqual(r["duration"], 31.0)      # Rear starts 1 s late and runs 30 s
                self.assertEqual(r["composite"], "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4")
                self.assertFalse(r["composite_uploaded"])
                # no note in the (empty) file: worked out from the cameras
                self.assertEqual(r["composite_layout"], ["Front", "Rear"])
            # 3 durations and both composites' layouts
            self.assertEqual(len(json.load(open(cache))), 5)

    def _weblist(self, *argv):
        import io
        import json
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(bmwcam.main(["weblist", *argv]), 0)
        return json.loads(buf.getvalue())["recordings"]

    def _snapshot_tree(self, d):
        """TeslaCam/BMWClips links into snapshots/snap-N/mnt -> mounts/snap-N,
        the way make_snapshot.sh and autofs lay them out."""
        root, snaps, mounts, composed = (os.path.join(d, x) for x in ("TeslaCam", "snapshots", "mounts", "composed"))
        day = os.path.join(root, "BMWClips/Manual/2026-10-07")
        os.makedirs(day)
        os.makedirs(composed)
        names = {}
        for n, cam in ((1, "Front"), (2, "Rear")):
            snap = os.path.join(snaps, f"snap-00000{n}")
            os.makedirs(os.path.join(mounts, f"snap-00000{n}"))
            os.makedirs(snap)
            open(os.path.join(snap, "snap.bin"), "w").close()
            os.symlink(os.path.join(mounts, f"snap-00000{n}"), os.path.join(snap, "mnt"))
            name = f"2026-10-07_08-27-1{n}_Manual_Camera_{cam}.mp4"
            with open(os.path.join(mounts, f"snap-00000{n}", name), "wb") as f:
                f.write(self.mp4(30))
            os.symlink(os.path.join(snap, "mnt", name), os.path.join(day, name))
            names[cam] = name
        return root, snaps, mounts, composed, day, names

    def test_weblist_snapshot_links_not_followed_once_cached(self):
        with tempfile.TemporaryDirectory() as d:
            root, snaps, mounts, composed, day, names = self._snapshot_tree(d)
            cache = os.path.join(d, "cache.json")
            argv = ["--root", root, "--composed-root", composed, "--snapshots", snaps, "--cache", cache]
            recs = self._weblist(*argv)
            self.assertEqual(recs[0]["durations"], {"Front": 30.0, "Rear": 30.0})
            # "unmount" the snapshots: a cached run must not need them
            shutil.rmtree(mounts)
            os.remove(cache + ".list")
            recs = self._weblist(*argv)
            self.assertEqual(recs[0]["durations"], {"Front": 30.0, "Rear": 30.0})
            # a released snapshot (no snap.bin) drops its clip
            shutil.rmtree(os.path.join(snaps, "snap-000002"))
            recs = self._weblist(*argv)
            self.assertEqual(recs[0]["cameras"], ["Front"])

    def test_weblist_result_cached_until_something_changes(self):
        with tempfile.TemporaryDirectory() as d:
            root, snaps, mounts, composed, day, names = self._snapshot_tree(d)
            cache = os.path.join(d, "cache.json")
            argv = ["--root", root, "--composed-root", composed, "--snapshots", snaps, "--cache", cache]
            first = self._weblist(*argv)
            calls = []
            real_build = bmwcam._weblist_build
            bmwcam._weblist_build = lambda a: calls.append(a) or real_build(a)
            try:
                self.assertEqual(self._weblist(*argv), first)
                self.assertEqual(calls, [])                 # served from <cache>.list
                comp = os.path.join(composed, "BMWComposed/Manual/2026-10-07")
                os.makedirs(comp)
                open(os.path.join(comp, "2026-10-07_08-27-11_Manual_Composite.mp4"), "w").close()
                recs = self._weblist(*argv)
                self.assertEqual(len(calls), 1)             # a new composite rebuilds it
                self.assertTrue(recs[0]["composite"])
            finally:
                bmwcam._weblist_build = real_build

    def test_weblist_waits_for_a_running_build(self):
        with tempfile.TemporaryDirectory() as d:
            root, snaps, mounts, composed, day, names = self._snapshot_tree(d)
            cache = os.path.join(d, "cache.json")
            argv = ["--root", root, "--composed-root", composed, "--snapshots", snaps, "--cache", cache,
                    "--lock-wait", "0.3"]
            first = self._weblist(*argv)
            os.remove(os.path.join(day, names["Rear"]))    # the cached list is now stale
            with open(cache + ".lock", "a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)           # another run is building it
                calls = []
                real_build = bmwcam._weblist_build
                bmwcam._weblist_build = lambda a: calls.append(a) or real_build(a)
                try:
                    # no second scan: the stale list is served after the wait
                    self.assertEqual(self._weblist(*argv), first)
                    self.assertEqual(calls, [])
                finally:
                    bmwcam._weblist_build = real_build
            self.assertEqual(self._weblist(*argv)[0]["cameras"], ["Front"])

    def test_compose_list_skips_uploaded(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            day = "BMWComposed/Manual/2026-10-07"
            os.makedirs(os.path.join(out, day))
            names = [f"{day}/2026-10-07_0{h}-00-00_Manual_Composite.mp4" for h in (1, 2)]
            for n in names:
                open(os.path.join(out, n), "w").close()
            uploaded = os.path.join(out, ".uploaded")
            with open(uploaded, "w") as f:
                f.write(names[0] + "\n" + f"{day}/deleted_Composite.mp4\n")
            lst, out_list, mp = (os.path.join(d, x) for x in ("list", "outlist", "map"))
            open(lst, "w").close()
            rc = bmwcam.main(["compose-list", "--root", d, "--list", lst, "--out-root", out,
                              "--out-list", out_list, "--map", mp, "--uploaded", uploaded])
            self.assertEqual(rc, 0)
            self.assertEqual(open(out_list).read().split(), [names[1]])
            # entries for deleted composites are dropped
            self.assertEqual(open(uploaded).read().split(), [names[0]])

    def test_weblist_without_clips(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as d:
            buf = io.StringIO()
            with redirect_stdout(buf):
                bmwcam.main(["weblist", "--root", d, "--composed-root", d, "--cache", "", "--compact"])
            self.assertEqual(buf.getvalue().strip(), '{"recordings": []}')


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg")
class FragmentedTest(unittest.TestCase):
    """The BMW Drive Recorder writes fragmented MP4: ftyp, moov (no samples),
    moof/mdat pairs, mfra at the end."""

    def test_duration_and_finished(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=6",
                            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
                            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                            "-frag_duration", "1000000", p], check=True)
            r = bmwcam.inspect_mp4(p)
            self.assertTrue(r["fragmented"])
            self.assertTrue(r["mfra"])
            self.assertEqual(r["duration_s"], 6.0)
            self.assertEqual(r["tracks"][0]["fps"], 30.0)
            # a file the car is still writing: no mfra yet, duration so far
            with open(p, "r+b") as f:
                f.truncate(os.path.getsize(p) // 2)
            r = bmwcam.inspect_mp4(p)
            self.assertFalse(r["mfra"])
            self.assertTrue(0 < r["duration_s"] < 6.0)


def make_clip(path, seconds=1, audio=False):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=25:d={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path]
    subprocess.run(cmd, check=True)


def read_lines(path):
    with open(path) as f:
        return f.read().splitlines()


def read_text(path):
    with open(path) as f:
        return f.read()


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg")
class ComposeListTest(unittest.TestCase):
    DAY = "BMWClips/Manual/2026-10-07"
    COMPOSITE = "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4"

    def setUp(self):
        for k in list(os.environ):
            if k.startswith("BMW_"):
                del os.environ[k]
        os.environ["BMW_COMPOSE_ALLOW_SOFTWARE"] = "true"
        os.environ["BMW_COMPOSE_TILE"] = "160x90"
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.root, self.store = os.path.join(d, "root"), os.path.join(d, "store")
        os.makedirs(os.path.join(self.root, self.DAY))
        os.makedirs(self.store)
        self.lst, self.out_root, self.out_list, self.map, self.defer, self.state = (
            os.path.join(d, x) for x in ("list", "out", "outlist", "map", "defer", "state.json"))
        self.ffmpeg, self.short = bmwcam.FFMPEG, bmwcam.SHORT_BYTES
        bmwcam.SHORT_BYTES = 1000           # test clips are far smaller than real ones

    def tearDown(self):
        bmwcam.FFMPEG, bmwcam.SHORT_BYTES = self.ffmpeg, self.short
        self.tmp.cleanup()

    def add(self, cam, stamp="08-27-18", seconds=1, truncate=False):
        name = f"2026-10-07_{stamp}_Manual_Camera_{cam}.mp4"
        src = os.path.join(self.store, name)
        make_clip(src, seconds)
        if truncate:
            with open(src, "r+b") as f:
                f.truncate(os.path.getsize(src) // 2)
        rel = f"{self.DAY}/{name}"
        os.symlink(src, os.path.join(self.root, rel))
        return rel

    def run_list(self, rels, *extra):
        with open(self.lst, "w") as f:
            f.write("SavedClips/2026-10-07_08-00-00/front.mp4\n" + "".join(r + "\n" for r in rels))
        rc = bmwcam.main(["compose-list", "--root", self.root, "--list", self.lst,
                          "--out-root", self.out_root, "--out-list", self.out_list, "--map", self.map,
                          "--defer", self.defer, "--state", self.state, "--accel", "software", *extra])
        self.assertEqual(rc, 0)

    def test_compose_list(self):
        rels = [self.add("Front"), self.add("Rear")]
        self.run_list(rels)
        self.assertEqual(read_lines(self.out_list), [self.COMPOSITE])
        self.assertEqual(sorted(l.split("\t")[1] for l in read_lines(self.map)), sorted(rels))
        self.assertEqual(read_lines(self.defer), [])
        self.assertTrue(bmwcam.inspect_mp4(os.path.join(self.out_root, self.COMPOSITE))["complete"])

    def test_siblings_complete_the_set(self):
        # Front and Rear were archived earlier; only Left is a candidate now.
        self.add("Front")
        self.add("Rear")
        left = self.add("Left")
        self.run_list([left])
        out = bmwcam.ffprobe(os.path.join(self.out_root, self.COMPOSITE))
        self.assertEqual((out["width"], out["height"]), (320, 180))   # 2x2 grid, not one tile
        self.assertEqual([l.split("\t")[1] for l in read_lines(self.map)], [left])

    def test_unfinished_clip_is_held_back_then_released(self):
        front = self.add("Front")
        rear = self.add("Rear", truncate=True)
        self.run_list([front, rear])
        # the unfinished file and the rest of its set wait for the next run
        self.assertEqual(read_lines(self.defer), sorted([front, rear]))
        self.assertEqual(read_lines(self.map), [])
        self.assertEqual(read_lines(self.out_list), [])
        # same size on the next run: cut off for good, upload it as is and
        # compose the rest of the set without it
        self.run_list([front, rear])
        self.assertEqual(read_lines(self.defer), [])
        self.assertEqual([l.split("\t")[1] for l in read_lines(self.map)], [front])

    def test_fragmented_clip_needs_mfra(self):
        # Between two fragments a file the car is still writing parses as
        # complete; only the mfra at the end says it's finished.
        name = "2026-10-07_08-27-18_Manual_Camera_Front.mp4"
        src = os.path.join(self.store, name)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=4",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
                        "-movflags", "+frag_keyframe+empty_moov+default_base_moof", src], check=True)
        self.assertTrue(bmwcam.clip_complete(src))
        r = bmwcam.inspect_mp4(src)
        mfra = next(b for b in r["boxes"] if b["type"] == "mfra")
        with open(src, "r+b") as f:
            f.truncate(mfra["offset"])          # cut at a fragment boundary
        r = bmwcam.inspect_mp4(src)
        self.assertTrue(r["complete"] and r["fragmented"] and not r["mfra"])
        self.assertFalse(bmwcam.clip_complete(src))
        rel = f"{self.DAY}/{name}"
        os.symlink(src, os.path.join(self.root, rel))
        self.run_list([rel])
        self.assertEqual(read_lines(self.defer), [rel])

    def test_cut_off_recording_composed_live_is_not_held_back(self):
        front = self.add("Front")
        rear = self.add("Rear", truncate=True)
        os.makedirs(os.path.dirname(os.path.join(self.out_root, self.COMPOSITE)))
        make_clip(os.path.join(self.out_root, self.COMPOSITE))
        self.run_list([front, rear])
        self.assertEqual(read_lines(self.defer), [])
        self.assertEqual(sorted(l.split("\t")[1] for l in read_lines(self.map)), sorted([front, rear]))

    def test_live_composite_is_picked_up(self):
        # bmwlive.py composed it already: mapped without encoding again
        front = self.add("Front")
        os.makedirs(os.path.dirname(os.path.join(self.out_root, self.COMPOSITE)))
        make_clip(os.path.join(self.out_root, self.COMPOSITE))
        bmwcam.ffmpeg_caps()
        bmwcam.FFMPEG = "false"
        self.run_list([front])
        self.assertEqual(read_lines(self.map), [f"{self.COMPOSITE}\t{front}"])

    def test_no_compose_only_defers_unfinished(self):
        front = self.add("Front")
        rear = self.add("Rear", truncate=True)
        self.run_list([front, rear], "--no-compose")
        self.assertEqual(read_lines(self.defer), [rear])
        self.assertEqual(read_lines(self.map), [])

    def test_failures_are_counted_and_given_up(self):
        os.environ["BMW_COMPOSE_MAX_FAILURES"] = "2"
        rels = [self.add("Front"), self.add("Rear")]
        bmwcam.ffmpeg_caps()
        bmwcam.FFMPEG = "false"             # every encode fails
        for expected in (1, 2, 2):
            self.run_list(rels)
            with open(self.state) as f:
                self.assertEqual(json.load(f)["failures"], {self.COMPOSITE: expected})
            self.assertEqual(read_lines(self.map), [])

    def test_bad_setting_still_lists_leftovers(self):
        os.makedirs(os.path.dirname(os.path.join(self.out_root, self.COMPOSITE)))
        make_clip(os.path.join(self.out_root, self.COMPOSITE))
        os.environ["BMW_COMPOSE_TILE"] = "huge"
        front = self.add("Front")
        self.run_list([front])
        # nothing can be encoded, but the existing composite is still listed
        # for upload and counts for its clip
        self.assertEqual(read_lines(self.out_list), [self.COMPOSITE])
        self.assertEqual(read_lines(self.map), [f"{self.COMPOSITE}\t{front}"])

    def test_audio_follows_delayed_camera(self):
        front = self.add("Front", seconds=3)
        name = "2026-10-07_08-27-19_Manual_Camera_Rear.mp4"
        make_clip(os.path.join(self.store, name), seconds=2, audio=True)
        rear = f"{self.DAY}/{name}"
        os.symlink(os.path.join(self.store, name), os.path.join(self.root, rear))
        self.run_list([front, rear])
        out = os.path.join(self.out_root, self.COMPOSITE)
        r = subprocess.run(["ffmpeg", "-v", "info", "-i", out, "-map", "0:a", "-af",
                            "silencedetect=n=-50dB:d=0.5", "-f", "null", "-"],
                           capture_output=True, text=True)
        end = [l for l in r.stderr.splitlines() if "silence_end" in l]
        self.assertTrue(end, r.stderr[-500:])
        silence = float(end[0].split("silence_end:")[1].split()[0])
        self.assertAlmostEqual(silence, 1.0, delta=0.15)

    # --composites-only (BMW_ARCHIVE_RAW=false): raw clips are only let
    # through when their set can't be composed at all.

    def test_failed_set_is_held_until_given_up(self):
        os.environ["BMW_COMPOSE_MAX_FAILURES"] = "2"
        rels = sorted([self.add("Front"), self.add("Rear")])
        bmwcam.ffmpeg_caps()
        bmwcam.FFMPEG = "false"             # every encode fails
        self.run_list(rels, "--composites-only")
        self.assertEqual(read_lines(self.defer), rels)      # retried next run
        self.assertEqual(read_lines(self.map), [])
        self.run_list(rels, "--composites-only")
        self.assertEqual(read_lines(self.defer), [])        # given up: upload raw

    def test_failed_set_is_not_held_when_raw_clips_are_uploaded(self):
        rels = [self.add("Front"), self.add("Rear")]
        bmwcam.ffmpeg_caps()
        bmwcam.FFMPEG = "false"
        self.run_list(rels)
        self.assertEqual(read_lines(self.defer), [])

    def test_set_left_over_by_time_budget_is_held(self):
        os.makedirs(os.path.dirname(os.path.join(self.out_root, self.COMPOSITE)))
        make_clip(os.path.join(self.out_root, self.COMPOSITE))
        done = self.add("Front")                            # already composed
        later = self.add("Front", stamp="09-00-00")         # needs encoding
        self.run_list([done, later], "--composites-only", "--max-seconds", "1e-9")
        self.assertEqual(read_lines(self.defer), [later])
        self.assertEqual(read_lines(self.map), [f"{self.COMPOSITE}\t{done}"])

    def test_set_composed_live_is_held(self):
        os.environ["BMW_LIVE_WAIT"] = "0"
        live_root = os.path.join(self.tmp.name, "live")
        os.makedirs(os.path.join(live_root, "2026-10-07_08-27-18_Manual"))
        front = self.add("Front")
        with open(os.path.join(live_root, "2026-10-07_08-27-18_Manual", "lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)    # as bmwlive.py holds it
            self.run_list([front], "--composites-only", "--live-root", live_root)
        self.assertEqual(read_lines(self.defer), [front])
        self.assertEqual(read_lines(self.map), [])

    def test_cut_off_clip_is_composed(self):
        front = self.add("Front")
        name = "2026-10-07_08-27-18_Manual_Camera_Rear.mp4"
        src = os.path.join(self.store, name)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=2",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                        "-movflags", "+frag_keyframe+empty_moov+default_base_moof", src], check=True)
        with open(src, "r+b") as f:
            f.truncate(os.path.getsize(src) * 3 // 4)     # power cut: no mfra
        rear = f"{self.DAY}/{name}"
        os.symlink(src, os.path.join(self.root, rear))
        self.run_list([front, rear], "--composites-only")
        self.assertEqual(read_lines(self.defer), sorted([front, rear]))
        # unchanged on the next run: composed as it is, nothing uploaded raw
        self.run_list([front, rear], "--composites-only")
        self.assertEqual(read_lines(self.defer), [])
        self.assertEqual(sorted(l.split("\t")[1] for l in read_lines(self.map)), sorted([front, rear]))

    def test_unreadable_cut_off_clip_is_uploaded_raw(self):
        front = self.add("Front")
        rear = self.add("Rear", truncate=True)              # plain MP4 without its moov
        self.run_list([front, rear], "--composites-only")
        self.run_list([front, rear], "--composites-only")
        self.assertEqual(read_lines(self.defer), [])
        self.assertEqual([l.split("\t")[1] for l in read_lines(self.map)], [front])

    def test_no_encoder_lets_raw_clips_through(self):
        front = self.add("Front")
        self.run_list([front], "--composites-only", "--no-compose")
        self.assertEqual(read_lines(self.defer), [])
        self.assertEqual(read_lines(self.map), [])

    def test_log_explains_archive_time_compose(self):
        log = os.path.join(self.tmp.name, "bmw.log")
        os.environ["BMW_LOG_FILE"] = log
        live_root = os.path.join(self.tmp.name, "live")
        os.makedirs(live_root)
        with open(os.path.join(live_root, ".failed"), "w") as f:
            f.write("2026-10-07_08-27-18_Manual\n")
        self.run_list([self.add("Front"), self.add("Rear")], "--composites-only", "--live-root", live_root)
        text = read_text(log)
        self.assertIn("no live composite (the live compose failed; see the bmwlive lines above); "
                      "composing it at archive time", text)
        self.assertIn("ffmpeg command: ", text)            # detail lines only go to bmw.log
        self.assertIn("compose-list finished in ", text)
        self.assertIn("  to upload: " + self.COMPOSITE, text)

    def test_live_state_reasons(self):
        cs = bmwcam.ClipSet("Manual")
        cs.clips["Front"] = bmwcam.parse_clip(os.path.join(self.root, self.DAY,
                                                           "2026-10-07_08-27-18_Manual_Camera_Front.mp4"))
        os.environ["BMW_LIVE"] = "false"
        self.assertIn("BMW_LIVE=false", bmwcam.live_state(self.tmp.name, cs))
        del os.environ["BMW_LIVE"]
        self.assertIn("hasn't run", bmwcam.live_state(os.path.join(self.tmp.name, "nope"), cs))
        os.makedirs(os.path.join(self.tmp.name, "2026-10-07_08-27-18_Manual"))
        self.assertIn(bmwcam.live_state(self.tmp.name, cs),
                      ("bmwlive.py has started it but not finished", "bmwlive.py stopped while composing it"))


class LogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "bmw.log")
        self.saved = {k: os.environ.pop(k) for k in ("BMW_LOG_FILE", "BMW_LOG_MAX_BYTES") if k in os.environ}

    def tearDown(self):
        for k in ("BMW_LOG_FILE", "BMW_LOG_MAX_BYTES"):
            os.environ.pop(k, None)
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def capture(self, fn, *parts):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            fn(*parts)
        return err.getvalue()

    def test_log_and_detail(self):
        os.environ["BMW_LOG_FILE"] = self.log
        self.assertIn("bmwcam: hello 1", self.capture(bmwcam.log, "hello", 1))
        self.assertEqual(self.capture(bmwcam.detail, "only in the file"), "")
        lines = read_lines(self.log)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith(": bmwcam: hello 1"))
        self.assertTrue(lines[1].endswith(": bmwcam: only in the file"))

    def test_detail_without_log_file_goes_to_stderr(self):
        self.assertIn("bmwcam: shown anyway", self.capture(bmwcam.detail, "shown anyway"))
        os.environ["BMW_LOG_FILE"] = os.path.join(self.tmp.name, "missing-dir", "bmw.log")
        self.assertIn("bmwcam: unwritable", self.capture(bmwcam.detail, "unwritable"))

    def test_rotate_keeps_newest_whole_lines(self):
        os.environ["BMW_LOG_FILE"] = self.log
        os.environ["BMW_LOG_MAX_BYTES"] = "1000"
        for i in range(100):
            bmwcam.append_log_file(f"line {i:03d} " + "x" * 20)
        self.assertLessEqual(os.path.getsize(self.log), 1000)
        lines = read_lines(self.log)
        self.assertEqual(lines[-1], "line 099 " + "x" * 20)
        self.assertTrue(all(l.startswith("line ") and len(l) == 29 for l in lines), lines[:2])

    def test_bmwlog_sh_upload_timing(self):
        root = os.path.join(self.tmp.name, "root")
        os.makedirs(os.path.join(root, "BMWComposed"))
        for n in ("a.mp4", "b.mp4"):
            with open(os.path.join(root, "BMWComposed", n), "wb") as f:
                f.write(b"x" * 5000)
        lst = os.path.join(self.tmp.name, "bmw_composed_files")
        with open(lst, "w") as f:
            f.write("BMWComposed/a.mp4\nBMWComposed/b.mp4\n")
        out = os.path.join(self.tmp.name, "rsync.out")
        with open(out, "w") as f:
            f.write("Number of regular files transferred: 1\nrsync error: timeout (code 30)\nnoise\n")
        # a.mp4 uploads (the archive modules delete what they upload), b.mp4 doesn't
        script = 'source "$1"; upload_begin "$2" "$3"; rm "$2/BMWComposed/a.mp4"; upload_end 30 "$4"'
        sh = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "run", "bmwlog.sh")
        subprocess.run(["bash", "-eu", "-c", script, "x", sh, root, lst, out],
                       env=dict(os.environ, BMW_LOG_FILE=self.log, ARCHIVE_SYSTEM="rsync"), check=True)
        text = read_text(self.log)
        self.assertIn("rsync: uploading BMW composites: 2 file(s), 10.0 KB from " + root, text)
        self.assertRegex(text, r"rsync: BMW composites FAILED \(exit code 30\) after [0-9.]+s: "
                               r"1 of 2 file\(s\) uploaded, ~\S+ MB/s \(1 still on the device\)")
        self.assertIn("upload:   rsync: rsync error: timeout (code 30)", text)
        self.assertNotIn("noise", text)
        self.assertIn("upload:   not uploaded: BMWComposed/b.mp4", text)
        self.assertNotIn("not uploaded: BMWComposed/a.mp4", text)
        # bmwlog_rotate keeps the newest half, starting at a whole line
        subprocess.run(["bash", "-eu", "-c", 'source "$1"; BMW_LOG_MAX_BYTES=300; bmwlog_rotate', "x", sh],
                       env=dict(os.environ, BMW_LOG_FILE=self.log), check=True)
        self.assertLessEqual(os.path.getsize(self.log), 150)
        self.assertTrue(read_text(self.log).endswith("not uploaded: BMWComposed/b.mp4\n"))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg")
class PruneRawTest(unittest.TestCase):
    DAY = "Manual/2026-10-07"

    def setUp(self):
        for k in list(os.environ):
            if k.startswith("BMW_"):
                del os.environ[k]
        os.environ["BMW_COMPOSE_ALLOW_SOFTWARE"] = "true"
        os.environ["BMW_COMPOSE_TILE"] = "160x90"
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.root, self.composed, self.live = (os.path.join(d, x) for x in ("cam", "composed", "live"))
        os.makedirs(os.path.join(self.root, self.DAY))

    def tearDown(self):
        self.tmp.cleanup()

    def raw(self, cam, stamp="08-27-18", seconds=2):
        path = os.path.join(self.root, self.DAY, f"2026-10-07_{stamp}_Manual_Camera_{cam}.mp4")
        make_clip(path, seconds)
        return path

    def compose(self, paths, record=True, used=None):
        """Compose like bmwlive/compose-list and record the sources;
        used: camera -> bytes that went in, if not the whole file."""
        s = bmwcam.group_clips(bmwcam.find_clips(paths))[0]
        bmwcam.compose_set(s, os.path.join(self.composed, s.output_relpath()), "software")
        if record:
            bmwcam.write_sources(self.composed, s.output_relpath(), {
                c.camera: (os.path.basename(c.path), (used or {}).get(c.camera, os.path.getsize(c.path)))
                for c in s.clips.values()})
        return s

    def prune(self, *extra):
        return bmwcam.main(["prune-raw", "--root", self.root, "--composed-root", self.composed,
                            "--live-root", self.live, *extra])

    def test_deletes_composed_sets_only(self):
        done = [self.raw("Front"), self.raw("Rear")]
        self.compose(done)
        waiting = [self.raw("Front", "09-00-00"), self.raw("Rear", "09-00-00")]
        self.prune("--dry-run")
        self.assertTrue(all(os.path.exists(p) for p in done + waiting))
        self.assertEqual(self.prune(), 0)
        self.assertFalse(any(os.path.exists(p) for p in done))
        self.assertTrue(all(os.path.exists(p) for p in waiting))

    def test_keeps_camera_cut_short_in_composite(self):
        # bmwlive lost the Front camera part way (I/O error): the composite
        # is full length, but has only part of Front
        front, rear = self.raw("Front"), self.raw("Rear")
        self.compose([front, rear], used={"Front": os.path.getsize(front) // 2})
        self.prune()
        self.assertTrue(os.path.exists(front))
        self.assertFalse(os.path.exists(rear))

    def test_keeps_file_that_grew_after_composing(self):
        front, rear = self.raw("Front", seconds=1), self.raw("Rear", seconds=1)
        self.compose([front, rear])
        self.raw("Front", seconds=5)            # the car's file is now bigger than what went in
        self.prune()
        self.assertTrue(os.path.exists(front))
        self.assertFalse(os.path.exists(rear))

    def test_keeps_camera_missing_from_composite(self):
        front = self.raw("Front")
        self.compose([front])
        rear = self.raw("Rear")
        self.prune()
        self.assertFalse(os.path.exists(front))
        self.assertTrue(os.path.exists(rear))

    def test_keeps_set_without_sources_record(self):
        paths = [self.raw("Front"), self.raw("Rear")]
        self.compose(paths, record=False)
        self.prune()
        self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_keeps_set_bmwlive_is_working_on(self):
        paths = [self.raw("Front"), self.raw("Rear")]
        s = self.compose(paths)
        lockdir = os.path.join(self.live, "2026-10-07_08-27-18_Manual")
        os.makedirs(lockdir)
        with open(os.path.join(lockdir, "lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            # live_busy opens the lock separately, so it sees it held
            self.assertTrue(bmwcam.live_busy(self.live, s))
            self.prune()
        self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_compose_list_records_sources(self):
        paths = [self.raw("Front"), self.raw("Rear")]
        lst = os.path.join(self.tmp.name, "list")
        with open(lst, "w") as f:
            for p in paths:
                f.write(os.path.relpath(p, self.root) + "\n")
        t = self.tmp.name
        bmwcam.main(["compose-list", "--root", self.root, "--list", lst, "--out-root", self.composed,
                     "--out-list", os.path.join(t, "outlist"), "--map", os.path.join(t, "map"),
                     "--live-root", self.live, "--accel", "software"])
        rel = "BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4"
        self.assertEqual(bmwcam.read_sources(self.composed, rel),
                         {"Front": {"name": os.path.basename(paths[0]), "bytes": os.path.getsize(paths[0])},
                          "Rear": {"name": os.path.basename(paths[1]), "bytes": os.path.getsize(paths[1])}})
        self.prune()
        self.assertFalse(any(os.path.exists(p) for p in paths))

if __name__ == "__main__":
    unittest.main(verbosity=1)
