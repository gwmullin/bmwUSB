#!/usr/bin/env python3
"""bmwlive - compose BMW Drive Recorder recordings while the car records them.

The car writes each camera as a fragmented MP4 (ftyp, moov, then a moof+mdat
fragment about every second, and an mfra box once the recording is finished)
and updates the file's size on the drive about every 30 s.  Fragments can be
decoded as they land, so instead of waiting until the car gets home, this
daemon builds each recording's multi-camera composite during the drive:

  * every --interval seconds it takes a copy-on-write snapshot of the cam
    disk image and mounts it read-only (never the live image), like
    bmw_probe.py and make_snapshot.sh do. The snapshot is skipped while the
    USB gadget hasn't written anything since the last one (nothing can have
    changed), apart from one every IDLE_SNAPSHOT_SECONDS as a safety net;
  * for each camera of a recording it appends the newly visible, complete
    MP4 boxes to a spool file in <root>/<stamp>_<type>/<Camera>.mp4 (a
    byte-for-byte prefix of the car's file, so it survives restarts);
  * one ffmpeg per recording reads the four spools through FIFOs, fed by a
    thread per camera, and composes them with bmwcam.build_command(live=True).
    ffmpeg waits for the slowest camera, which keeps them in sync;
  * when every camera has its mfra (or has stopped growing for
    BMW_LIVE_STALL_SECONDS, e.g. after a power cut), the feeds are closed,
    ffmpeg finishes, and the composite is moved into
    /backingfiles/bmw_composed/BMWComposed/... where archiveloop uploads it
    like any other.

Only recordings that are seen while being written, or that appear after the
daemon started, are composed here; older finished recordings are left to
'bmwcam.py compose-list' at archive time.  compose-list waits for a
recording this daemon is working on (lock file in its directory) instead of
encoding it twice.  A recording that fails here is recorded in <root>/.failed
and left to compose-list.

One recording is encoded at a time; others keep spooling and catch up (the
RK3566 encodes a 4-camera composite at ~1.8x realtime).  Above
BMW_LIVE_MAX_TEMP (C) the feeders pause until the board has cooled by 5 C.

Usage:
    bmwlive.py run [--interval 5]          (started by archiveloop when BMW_LIVE=true)
    bmwlive.py run --dir PATH --once ...   (testing, with tools/bmw_fake_recorder.py)
    bmwlive.py status
"""

import argparse
import datetime
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bmwcam  # noqa: E402
import bmw_probe  # noqa: E402  (snapshot sources)

DEFAULT_ROOT = "/backingfiles/bmw_live"
DEFAULT_COMPOSED = "/backingfiles/bmw_composed"
DEFAULT_IMAGE = "/backingfiles/cam_disk.bin"
IDLE_SNAPSHOT_SECONDS = 300     # snapshot at least this often, even if the car wrote nothing
SLOW_REPORT_SECONDS = 300       # at most one "snapshot is slow" line per this many seconds
EXIT_UNAVAILABLE = 3    # archiveloop doesn't restart bmwlive after this
KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_.+$")
COPY_CHUNK = 4 * 1024 * 1024
FAKE_HWCLOCK_DATA = "/etc/fake-hwclock.data"
CLOCK_SAVE_SECONDS = 60     # save the clock this often while a recording is being handled


PLAIN_LOG = False      # --plain: archiveloop adds its own timestamps


def log(*parts):
    """stdout (archiveloop adds it to archiveloop.log) and BMW_LOG_FILE."""
    text = " ".join(str(p) for p in parts)
    if PLAIN_LOG:
        print("bmwlive:", text, flush=True)
    else:
        print(f"{bmwcam.log_stamp()}: bmwlive: {text}", flush=True)
    bmwcam.append_log_file(f"{bmwcam.log_stamp()}: bmwlive: {text}")


def detail(*parts):
    """BMW_LOG_FILE only (stdout when it isn't set)."""
    line = f"{bmwcam.log_stamp()}: bmwlive: " + " ".join(str(p) for p in parts)
    if not bmwcam.append_log_file(line):
        print(line, flush=True)


def env_float(name, default):
    try:
        return float(bmwcam.env(name, str(default)))
    except ValueError:
        return default


def sync_clock(start, tolerance=None, data_file=None, run=subprocess.run):
    """Reset the clock to the time the car just named a new recording after.

    The car names each recording after its own clock when it starts it, so a
    file that has just appeared tells us the time even without a network.
    The time (car local time, so the board's time zone) is written to
    fake-hwclock's data file and loaded with 'fake-hwclock load force', which
    sets the system clock and keeps that time across a reboot; without
    fake-hwclock the clock is set with date(1).  Nothing is done when the
    clock is within BMW_SET_CLOCK_TOLERANCE seconds (default 30) already.
    Returns the number of seconds the clock moved (0 if it wasn't changed)."""
    if tolerance is None:
        tolerance = env_float("BMW_SET_CLOCK_TOLERANCE", 30)
    data_file = data_file or FAKE_HWCLOCK_DATA
    target = start.timestamp()          # naive datetime: the board's local time
    off = target - time.time()
    if abs(off) <= tolerance:
        return 0
    old = bmwcam.log_stamp()
    try:
        if shutil.which("fake-hwclock"):
            utc = datetime.datetime.fromtimestamp(target, datetime.timezone.utc)
            with open(data_file, "w") as f:
                f.write(utc.strftime("%Y-%m-%d %H:%M:%S") + "\n")
            cmd = ["fake-hwclock", "load", "force"]
        else:
            cmd = ["date", "-s", f"@{int(target)}"]
        r = run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {(r.stdout or '').strip()}")
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        log(f"couldn't set the clock to {start:%Y-%m-%d %H:%M:%S} from a new recording: {e}")
        return 0
    log(f"time updated from the car's new recording: clock was {old}, set to "
        f"{start:%Y-%m-%d %H:%M:%S} ({'+' if off > 0 else '-'}{abs(off):.0f}s, via {cmd[0]})")
    return off


def save_clock(data_file=None, now=None):
    """Write the current time to fake-hwclock's data file, so a power cut
    doesn't set the clock back to when it was last saved (the board has no
    real-time clock and fake-hwclock otherwise only saves at shutdown).
    Never moves the saved time backwards. Returns True if it wrote."""
    # /etc/fake-hwclock.data is a link into /mutable on a read-only root
    data_file = os.path.realpath(data_file or FAKE_HWCLOCK_DATA)
    now = time.time() if now is None else now
    try:
        with open(data_file) as f:
            saved = datetime.datetime.strptime(f.read().strip(), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc).timestamp()
        if saved >= now:
            return False
    except (OSError, ValueError):
        pass    # missing or unreadable: write a fresh one
    utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    tmp = f"{data_file}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            f.write(utc.strftime("%Y-%m-%d %H:%M:%S") + "\n")
        os.replace(tmp, data_file)
    except OSError as e:
        detail(f"couldn't save the clock to {data_file}: {e}")
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def board_temp():
    """CPU temperature in C, or None if the board doesn't report one."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000
    except (OSError, ValueError):
        return None


def ends_with_mfra(path):
    """True if a fragmented MP4 has been finished: it ends with mfra/mfro."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() < 16:
                return False
            f.seek(-16, os.SEEK_END)
            tail = f.read(16)
    except OSError:
        return False
    return tail[4:8] == b"mfro"


def copy_new_boxes(src, spool):
    """Append the complete top-level boxes of src beyond the end of spool.

    spool is always a whole-box prefix of src (a fragment's moof only goes in
    with its mdat), so its size is where to continue.  Returns (bytes_added, finished), finished meaning the closing
    mfra box has been copied."""
    have = os.path.getsize(spool) if os.path.exists(spool) else 0
    size = os.path.getsize(src)
    if size < have:
        raise RuntimeError(f"{src} shrank from {have} to {size} bytes")
    end = have
    finished = False
    with open(src, "rb") as f:
        def read_at(off, n):
            f.seek(off)
            return f.read(n)

        for typ, off, bsize, _, flags in bmwcam.iter_boxes(read_at, have, size):
            if flags & {"truncated", "corrupt", "open"}:
                break
            if typ == b"moof":
                continue        # taken together with the mdat that follows it
            end = off + bsize
            if typ == b"mfra":
                finished = True
                break
        if end > have:
            f.seek(have)
            with open(spool, "ab") as out:
                left = end - have
                while left:
                    buf = f.read(min(COPY_CHUNK, left))
                    if not buf:
                        raise RuntimeError(f"short read from {src}")
                    out.write(buf)
                    left -= len(buf)
                out.flush()
                os.fsync(out.fileno())
    if not finished and have and end == have and size == have:
        # nothing new; it may already have been finished on an earlier poll
        finished = ends_with_mfra(spool)
    return end - have, finished


class Recording:
    """One recording (all its cameras) being spooled and composed."""

    def __init__(self, root, key):
        self.key = key
        self.dir = os.path.join(root, key)
        os.makedirs(self.dir, exist_ok=True)
        self.lockf = open(os.path.join(self.dir, "lock"), "a")
        fcntl.flock(self.lockf, fcntl.LOCK_EX)    # tells compose-list we're on it
        self.clips = {}         # camera -> bmwcam.Clip (original file name)
        self.src = {}           # camera -> path in the current snapshot
        self.last_growth = {}   # camera -> monotonic time it last grew
        self.polls = 0
        self.failed_starts = 0
        self.camera_added = time.monotonic()
        self.created = time.monotonic()
        self.last_progress = time.monotonic()
        self.spooled = {}       # camera -> bytes spooled since the last progress line
        for name in os.listdir(self.dir):
            if name.endswith(".mp4") and not name.endswith(".partial.mp4"):
                c = bmwcam.parse_clip(name)
                if c:
                    self.clips[c.camera] = c
                    self.last_growth[c.camera] = time.monotonic()

    # -- files -------------------------------------------------------------
    def spool(self, cam):
        return os.path.join(self.dir, os.path.basename(self.clips[cam].path))

    def done_marker(self, cam):
        return os.path.join(self.dir, cam + ".done")

    def is_done(self, cam):
        return os.path.exists(self.done_marker(cam))

    def mark_done(self, cam, why):
        if not self.is_done(cam):
            with open(self.done_marker(cam), "w") as f:
                f.write(why + "\n")
            log(f"{self.key}: {cam} {why}")

    def all_done(self):
        return bool(self.clips) and all(self.is_done(c) for c in self.clips)

    def ready_to_encode(self):
        """Every camera has at least its header (ftyp+moov) and a fragment."""
        if not self.clips or self.polls < 2:
            return False
        # cameras of one recording start within BMW_GROUP_TOLERANCE seconds;
        # wait until no new one has turned up for that long
        settle = max(2.0, env_float("BMW_GROUP_TOLERANCE", 2) + 1)
        if time.monotonic() - self.camera_added < settle:
            return False
        for cam in self.clips:
            try:
                r = bmwcam.inspect_mp4(self.spool(cam))
            except OSError:
                return False
            if not r["moov"] or not r["moof_count"]:
                return False
        return True

    def clipset(self):
        s = bmwcam.ClipSet(next(iter(self.clips.values())).event_type)
        s.clips = dict(self.clips)
        return s

    # -- polling -----------------------------------------------------------
    def update(self, clipset, stall_s):
        """Spool new data from the snapshot's files; returns True if the set
        of cameras changed (a running encode must restart)."""
        self.polls += 1
        changed = False
        now = time.monotonic()
        for cam in clipset.cameras:
            clip = clipset.clips[cam]
            if cam not in self.clips:
                self.clips[cam] = bmwcam.Clip(clip.path, clip.rel, clip.start, clip.event_type,
                                              clip.camera, clip.stamp)
                self.last_growth[cam] = now
                self.camera_added = now
                changed = True
                if self.polls > 1:
                    detail(f"{self.key}: camera {cam} joined ({os.path.basename(clip.path)})")
            self.src[cam] = clip.path
            if self.is_done(cam):
                continue
            try:
                added, finished = copy_new_boxes(clip.path, self.spool(cam))
            except (OSError, RuntimeError) as e:
                log(f"{self.key}: {cam}: {e}")
                continue
            if added:
                self.last_growth[cam] = now
                self.spooled[cam] = self.spooled.get(cam, 0) + added
            if finished:
                self.mark_done(cam, "finished")
        self.check_stalled(stall_s, present=set(clipset.cameras))
        self.report_progress()
        return changed

    def report_progress(self, force=False):
        """A progress line every BMW_LIVE_PROGRESS_SECONDS (default 60)."""
        every = env_float("BMW_LIVE_PROGRESS_SECONDS", 60)
        now = time.monotonic()
        if not force and (every <= 0 or now - self.last_progress < every):
            return
        elapsed = now - self.last_progress
        self.last_progress = now
        parts = []
        for cam in sorted(self.clips):
            try:
                r = bmwcam.inspect_mp4(self.spool(cam))
                dur = r.get("duration_s") or 0
                size = r["size"]
            except OSError:
                dur, size = 0, 0
            state = " done" if self.is_done(cam) else ""
            parts.append(f"{cam} {dur:.0f}s/{size / 1e6:.1f}MB (+{self.spooled.get(cam, 0) / 1e6:.1f}MB){state}")
        self.spooled = {}
        detail(f"{self.key}: spooled in the last {elapsed:.0f}s: {', '.join(parts) or 'nothing yet'}")

    def check_stalled(self, stall_s, present=()):
        now = time.monotonic()
        for cam in self.clips:
            if self.is_done(cam):
                continue
            idle = now - self.last_growth.get(cam, now)
            if idle > stall_s:
                why = "stopped growing without being finished" if cam in present else "disappeared from the drive"
                self.mark_done(cam, f"{why} ({idle:.0f}s); using what was written")

    def close(self, remove):
        try:
            self.lockf.close()
        except OSError:
            pass
        if remove:
            shutil.rmtree(self.dir, ignore_errors=True)


class Encoder:
    """ffmpeg composing one Recording from its spools, fed through FIFOs."""

    def __init__(self, rec, accel):
        self.rec = rec
        self.accel = accel
        self.stop = threading.Event()
        self.out = os.path.join(rec.dir, "composite.partial.mp4")
        self.threads = []
        self.started = time.monotonic()
        self.hot = False

        cs = rec.clipset()
        infos = {}
        live_cs = bmwcam.ClipSet(cs.event_type)
        for cam in cs.cameras:
            spool = rec.spool(cam)
            infos[cam] = self.spool_info(spool)
            fifo = os.path.join(rec.dir, cam + ".fifo")
            if os.path.exists(fifo):
                os.unlink(fifo)
            os.mkfifo(fifo)
            c = cs.clips[cam]
            live_cs.clips[cam] = bmwcam.Clip(fifo, c.rel, c.start, c.event_type, c.camera, c.stamp)
        if os.path.exists(self.out):
            os.unlink(self.out)
        cmd = bmwcam.build_command(live_cs, infos, self.out, accel, live=True)
        for cam in cs.cameras:
            detail(f"{rec.key}: {cam} input {bmwcam.describe_info(infos[cam])}, starts +{cs.offset(cam):.0f}s")
        detail(f"{rec.key}: ffmpeg command: {bmwcam.shlex.join(cmd)}")
        self.cameras = cs.cameras
        self.logf = open(os.path.join(rec.dir, "ffmpeg.log"), "w")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.logf, stderr=self.logf)
        for cam in cs.cameras:
            t = threading.Thread(target=self.feed, args=(cam, live_cs.clips[cam].path), daemon=True)
            t.start()
            self.threads.append(t)
        log(f"{rec.key}: encoding {'+'.join(cs.cameras)} live ({accel})")

    @staticmethod
    def spool_info(path):
        info = {"width": None, "height": None, "fps": None, "duration": None,
                "codec": None, "has_audio": False}
        r = bmwcam.inspect_mp4(path)
        for t in r["tracks"]:
            if t.get("handler") == "vide" and info["width"] is None:
                info.update(width=t.get("width"), height=t.get("height"), fps=t.get("fps"),
                            codec=t.get("codec"))
            elif t.get("handler") == "soun":
                info["has_audio"] = True
        return info

    def cool_enough(self):
        limit = env_float("BMW_LIVE_MAX_TEMP", 80)
        temp = board_temp()
        if temp is None:
            return True
        if self.hot and temp < limit - 5:
            self.hot = False
            log(f"{self.rec.key}: board cooled to {temp:.0f}C, resuming")
        elif not self.hot and temp >= limit:
            self.hot = True
            log(f"{self.rec.key}: board at {temp:.0f}C, pausing until it cools")
        return not self.hot

    def feed(self, cam, fifo):
        spool = self.rec.spool(cam)
        try:
            with open(fifo, "wb") as out, open(spool, "rb") as src:
                while not self.stop.is_set():
                    if not self.cool_enough():
                        time.sleep(2)
                        continue
                    buf = src.read(1024 * 1024)
                    if buf:
                        out.write(buf)
                        continue
                    if self.rec.is_done(cam) and src.tell() >= os.path.getsize(spool):
                        break
                    time.sleep(0.5)
        except (BrokenPipeError, OSError):
            pass    # ffmpeg exited; poll() reports it

    def poll(self):
        return self.proc.poll()

    def kill(self):
        self.stop.set()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.cleanup()

    def cleanup(self):
        self.stop.set()
        for t in self.threads:
            t.join(2)
        self.logf.close()
        for cam in self.cameras:
            try:
                os.unlink(os.path.join(self.rec.dir, cam + ".fifo"))
            except OSError:
                pass

    def error_text(self):
        try:
            with open(os.path.join(self.rec.dir, "ffmpeg.log")) as f:
                return f.read().strip()[-1500:]
        except OSError:
            return ""


class BurnJob:
    """ffmpeg drawing telemetry into a finished live composite (one more
    encode of the composite). Runs in the encoder's slot; the recording keeps
    its lock until it's done, so compose-list waits for it."""

    def __init__(self, rec, src, burn, accel, fps, result):
        self.rec = rec
        self.src = src
        self.ass, self.keys = burn
        self.result = result        # (seconds composed, expected, encode start)
        self.out = os.path.join(rec.dir, "composite.burnin.mp4")
        self.started = time.monotonic()
        self.hot = False
        cmd = bmwcam.build_burnin_command(src, self.out, self.ass, self.keys, accel, fps,
                                          bmwcam.composite_comment(src))
        detail(f"{rec.key}: telemetry burn-in command: {bmwcam.shlex.join(cmd)}")
        self.logf = open(os.path.join(rec.dir, "burnin.log"), "w")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.logf, stderr=self.logf)
        log(f"{rec.key}: burning {', '.join(self.keys)} into the composite ({accel})")

    def poll(self):
        return self.proc.poll()

    def kill(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.cleanup()

    def cleanup(self):
        if not self.logf.closed:
            self.logf.close()
        bmwcam._unlink(self.ass)

    def error_text(self):
        try:
            with open(os.path.join(self.rec.dir, "burnin.log")) as f:
                return f.read().strip()[-1500:]
        except OSError:
            return ""


class Live:
    def __init__(self, args):
        self.args = args
        self.root = args.root
        self.composed_root = args.composed_root
        os.makedirs(self.root, exist_ok=True)
        self.lockf = open(os.path.join(self.root, ".lock"), "a")
        try:
            fcntl.flock(self.lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log(f"another bmwlive is already running (lock {self.root}/.lock)")
            sys.exit(EXIT_UNAVAILABLE)
        if args.dir:
            self.source = bmw_probe.DirSource(args.dir)
        else:
            if os.geteuid() != 0:
                sys.exit("image mode needs root (mount); run with sudo or use --dir")
            self.source = bmw_probe.ImageSource(args.image, os.path.join(self.root, ".work"))
        self.stall_s = env_float("BMW_LIVE_STALL_SECONDS", 90)
        self.recs = {}
        self.encoder = None
        self.first_poll = True
        self.failed = self.read_failed()
        self.stopping = False
        self.handled = 0
        self.skipped = set()        # keys whose skip reason was logged
        self.last_encode_report = time.monotonic()
        # the car can only change the drive through the USB gadget, so while
        # its write counter stands still a new snapshot would show nothing new
        self.watch_gadget = not args.dir
        self.gadget_written = None      # gadget write counter at the last snapshot
        self.last_snapshot = 0.0
        self.paused_since = None        # when snapshots were paused for lack of writes
        self.slow_reported = 0.0
        # set the clock from new recordings' names (not for --dir testing)
        self.set_clock = not args.dir and bmwcam.env("BMW_SET_CLOCK", "true") == "true"
        # and keep fake-hwclock's saved time current while recordings are handled
        self.keep_clock = self.set_clock and shutil.which("fake-hwclock") is not None
        self.clock_saved = 0.0
        try:
            self.accel = bmwcam.choose_accel(args.accel)
        except RuntimeError as e:
            log(str(e))
            sys.exit(EXIT_UNAVAILABLE)
        if self.accel == "software" and bmwcam.env("BMW_COMPOSE_ALLOW_SOFTWARE", "false") != "true":
            log("no hardware HEVC encoder (hevc_rkmpp); live composing needs one "
                "(or BMW_COMPOSE_ALLOW_SOFTWARE=true). See doc/BMW.md.")
            sys.exit(EXIT_UNAVAILABLE)
        # recordings left from before a restart or power cut
        for name in sorted(os.listdir(self.root)):
            if KEY_RE.match(name) and os.path.isdir(os.path.join(self.root, name)):
                rec = Recording(self.root, name)
                if rec.clips:
                    self.recs[name] = rec
                    log(f"{name}: resuming after restart")
                else:
                    rec.close(remove=True)

    # -- bookkeeping ---------------------------------------------------------
    def failed_path(self):
        return os.path.join(self.root, ".failed")

    def read_failed(self):
        try:
            with open(self.failed_path()) as f:
                return {line.strip() for line in f if line.strip()}
        except OSError:
            return set()

    def mark_failed(self, rec, why):
        log(f"{rec.key}: live compose failed, leaving it to the archive step: {why}")
        self.failed.add(rec.key)
        with open(self.failed_path(), "a") as f:
            f.write(rec.key + "\n")
        rec.close(remove=True)
        self.recs.pop(rec.key, None)

    def composite_path(self, clipset):
        return os.path.join(self.composed_root, clipset.output_relpath())

    # -- main loop -----------------------------------------------------------
    def car_idle(self):
        """True if the car certainly hasn't written to the drive since the last
        snapshot. Returns the gadget's write counter too (None if unknown)."""
        written = bmw_probe.gadget_io()[0] if self.watch_gadget else None
        idle = (written is not None and written == self.gadget_written and not self.first_poll
                and time.monotonic() - self.last_snapshot < IDLE_SNAPSHOT_SECONDS)
        return idle, written

    def poll(self):
        idle, written = self.car_idle()
        if idle:
            if self.paused_since is None:
                self.paused_since = time.monotonic()
                detail("the car isn't writing to the drive; snapshots paused until it does")
            # nothing changed on the drive, so nothing grew either
            for rec in list(self.recs.values()):
                rec.check_stalled(self.stall_s, present=set(rec.clips))
            return
        if self.paused_since is not None:
            detail(f"the car is writing again; snapshots resumed after "
                   f"{time.monotonic() - self.paused_since:.0f}s")
            self.paused_since = None
        mnt, took = self.source.acquire()
        self.last_snapshot = time.monotonic()
        if took > self.args.interval / 2 and time.monotonic() - self.slow_reported > SLOW_REPORT_SECONDS:
            self.slow_reported = time.monotonic()
            detail(f"snapshot of the drive took {took:.1f}s (polling every {self.args.interval:.0f}s); "
                   "the cam disk image may be badly fragmented")
        try:
            sets = bmwcam.group_clips(bmwcam.find_clips([mnt]))
            seen = set()
            started_now = []    # start times of recordings the car began since the last poll
            for s in sets:
                key = f"{s.stamp}_{s.event_type}"
                rec = self.recs.get(key)
                if rec is None:
                    if key in self.failed or os.path.exists(self.composite_path(s)):
                        if key not in self.skipped:
                            self.skipped.add(key)
                            detail(f"{key}: skipped, " + ("its live compose failed earlier (the archive step composes it)"
                                                          if key in self.failed else "already composed"))
                        continue
                    unfinished = any(not ends_with_mfra(s.clips[c].path) for c in s.cameras)
                    if not (unfinished or not self.first_poll):
                        # finished before we started: compose-list's job
                        if key not in self.skipped:
                            self.skipped.add(key)
                            detail(f"{key}: finished before bmwlive.py started; left to the archive step")
                        continue
                    if unfinished and not self.first_poll:
                        started_now.append(min(c.start for c in s.clips.values()))
                    rec = Recording(self.root, key)
                    self.recs[key] = rec
                    self.handled += 1
                    log(f"{key}: new recording ({'+'.join(s.cameras)}"
                        f"{', in progress' if unfinished else ''})")
                seen.add(key)
                if rec.update(s, self.stall_s) and self.encoder and self.encoder.rec is rec:
                    log(f"{key}: camera set changed, restarting its encode")
                    self.encoder.kill()
                    self.encoder = None
            for key, rec in list(self.recs.items()):
                if key not in seen:
                    rec.check_stalled(self.stall_s)
            if started_now and self.set_clock:
                sync_clock(max(started_now))
        finally:
            self.source.release()
        self.first_poll = False
        self.gadget_written = written

    def schedule(self):
        enc = self.encoder
        if enc is not None:
            rc = enc.poll()
            if rc is None:
                every = env_float("BMW_LIVE_PROGRESS_SECONDS", 60)
                if every > 0 and time.monotonic() - self.last_encode_report >= every:
                    self.last_encode_report = time.monotonic()
                    try:
                        size = os.path.getsize(enc.out)
                    except OSError:
                        size = 0
                    detail(f"{enc.rec.key}: encoding for {time.monotonic() - enc.started:.0f}s, "
                           f"composite so far {size / 1e6:.1f} MB"
                           + (", paused (board too hot)" if enc.hot else ""))
                return
            self.encoder = None
            enc.cleanup()
            if isinstance(enc, BurnJob):
                self.finish_burn(enc, rc)
            else:
                self.finish(enc, rc)
            if self.encoder is not None:
                return      # the burn-in pass of the recording just composed
        for key in sorted(self.recs):
            rec = self.recs[key]
            if rec.ready_to_encode():
                rec.report_progress(force=True)
                self.last_encode_report = time.monotonic()
                try:
                    self.encoder = Encoder(rec, self.accel)
                except (OSError, RuntimeError, ValueError) as e:
                    self.mark_failed(rec, f"couldn't start ffmpeg: {e}")
                return

    def finish(self, enc, rc):
        rec = enc.rec
        detail(f"{rec.key}: ffmpeg exited {rc} after {time.monotonic() - enc.started:.0f}s")
        if not rec.all_done():
            # ffmpeg stopped before the recording ended: a camera's data is bad
            # or ffmpeg crashed. Retry once from the spools, then give up.
            rec.failed_starts += 1
            if rec.failed_starts < 2:
                log(f"{rec.key}: ffmpeg exited early ({rc}), restarting: {enc.error_text()[-300:]}")
                return
            self.mark_failed(rec, f"ffmpeg exited early ({rc}): {enc.error_text()}")
            return
        if rc != 0:
            self.mark_failed(rec, f"ffmpeg failed ({rc}): {enc.error_text()}")
            return
        expected = 0.0
        cs = rec.clipset()
        for cam in cs.cameras:
            d = bmwcam.inspect_mp4(rec.spool(cam)).get("duration_s") or 0
            expected = max(expected, cs.offset(cam) + d)
        r = bmwcam.inspect_mp4(enc.out)
        got = r.get("duration_s") or 0
        if not r["complete"] or got < expected - 2:
            self.mark_failed(rec, f"composite incomplete ({got:.1f}s of {expected:.1f}s)")
            return
        final = self.composite_path(cs)
        os.makedirs(os.path.dirname(final), exist_ok=True)
        # telemetry: the sidecar next to the composite, and the burn-in pass
        # if some values are to be drawn into the video
        if bmwcam.telemetry_sidecar(cs, final, got):
            video = next((t for t in r["tracks"] if t.get("handler") == "vide"), {})
            burn = None
            if video.get("width"):
                burn = bmwcam.prepare_burnin(cs, final, got, (video["width"], video["height"]))
            if burn:
                try:
                    self.encoder = BurnJob(rec, enc.out, burn, self.accel, video.get("fps"),
                                           (got, expected, enc.started))
                    return      # published when the burn-in is done (finish_burn)
                except (OSError, ValueError) as e:
                    log(f"{rec.key}: couldn't start the telemetry burn-in: {e}")
                    bmwcam._unlink(burn[0])
        self.publish(rec, enc.out, got, expected, enc.started)

    def finish_burn(self, job, rc):
        rec = job.rec
        got, expected, enc_started = job.result
        r = bmwcam.inspect_mp4(job.out) if os.path.exists(job.out) else {"complete": False}
        if rc == 0 and r["complete"] and (r.get("duration_s") or 0) >= got - 2:
            log(f"{rec.key}: burned {', '.join(job.keys)} into the composite "
                f"in {time.monotonic() - job.started:.0f}s")
            bmwcam._unlink(job.src)
            src = job.out
        else:
            log(f"{rec.key}: telemetry burn-in failed ({rc}): {job.error_text()[-300:]}; "
                "keeping the composite without it")
            bmwcam._unlink(job.out)
            src = job.src
        self.publish(rec, src, got, expected, enc_started)

    def publish(self, rec, src, got, expected, enc_started):
        """Move a finished composite into place and let the recording go."""
        cs = rec.clipset()
        final = self.composite_path(cs)
        # what went in, per camera, so BMW_DELETE_RAW only deletes a raw file
        # the composite has all of (the spool is a byte-for-byte prefix of it)
        try:
            bmwcam.write_sources(self.composed_root, cs.output_relpath(),
                                 {cam: (os.path.basename(rec.spool(cam)), os.path.getsize(rec.spool(cam)))
                                  for cam in cs.cameras})
        except OSError as e:
            log(f"{rec.key}: couldn't record what went into the composite: {e}")
        os.replace(src, final)
        took = time.monotonic() - enc_started
        log(f"{rec.key}: composed {got:.1f}s of video live -> {os.path.relpath(final, self.composed_root)} "
            f"({os.path.getsize(final) / 1e6:.1f} MB, encode ran {took:.0f}s)")
        detail(f"{rec.key}: recording tracked for {time.monotonic() - rec.created:.0f}s, "
               f"expected {expected:.1f}s of video; the archive step will upload the composite as is")
        rec.close(remove=True)
        self.recs.pop(rec.key, None)

    def idle(self):
        return not self.recs and self.encoder is None

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stopping", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "stopping", True))
        log(f"started (interval {self.args.interval}s, {self.accel}, stall {self.stall_s:.0f}s)")
        detail(f"spool {self.root}, composites to {self.composed_root}, max temp "
               f"{env_float('BMW_LIVE_MAX_TEMP', 80):.0f}C, progress every "
               f"{env_float('BMW_LIVE_PROGRESS_SECONDS', 60):.0f}s, {len(self.failed)} recording(s) "
               "previously failed and left to the archive step")
        started = time.monotonic()
        try:
            while not self.stopping:
                t0 = time.monotonic()
                try:
                    self.poll()
                except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                    log(f"poll failed: {e}")
                self.schedule()
                if self.keep_clock and not self.idle() and \
                        time.monotonic() - self.clock_saved >= CLOCK_SAVE_SECONDS:
                    self.clock_saved = time.monotonic()
                    save_clock()
                if self.args.once and self.idle() and self.handled:
                    break
                if self.args.duration and time.monotonic() - started > self.args.duration:
                    break
                # wait out the interval, but rest at least half of it after a
                # slow poll, so a slow snapshot can't run back to back
                deadline = max(t0 + self.args.interval, time.monotonic() + self.args.interval / 2)
                while not self.stopping and time.monotonic() < deadline:
                    time.sleep(0.2)
                    if self.encoder and self.encoder.poll() is not None:
                        break   # finish promptly
        finally:
            if self.encoder:
                log(f"{self.encoder.rec.key}: stopping, the encode restarts from its spool next time")
                self.encoder.kill()
            for rec in self.recs.values():
                rec.close(remove=False)
            self.source.cleanup()
            log(f"stopped ({len(self.recs)} recording(s) left in the spool for next time)")
        return 0


def cmd_run(args):
    global PLAIN_LOG
    PLAIN_LOG = args.plain
    return Live(args).run()


def cmd_status(args):
    root = args.root
    if not os.path.isdir(root):
        print("no live recordings")
        return 0
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not (KEY_RE.match(name) and os.path.isdir(d)):
            continue
        parts = []
        for f in sorted(os.listdir(d)):
            c = bmwcam.parse_clip(f)
            if c:
                done = os.path.exists(os.path.join(d, c.camera + ".done"))
                r = bmwcam.inspect_mp4(os.path.join(d, f))
                parts.append(f"{c.camera} {r.get('duration_s') or 0:.0f}s{' done' if done else ''}")
        enc = os.path.exists(os.path.join(d, "composite.partial.mp4"))
        print(f"{name}: {', '.join(parts)}{'  [encoding]' if enc else ''}")
    failed = os.path.join(root, ".failed")
    if os.path.exists(failed):
        print("failed (left to the archive step):", ", ".join(open(failed).read().split()))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=DEFAULT_ROOT, help="spool directory (default %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="watch the drive and compose recordings live")
    p.add_argument("--interval", type=float, default=float(bmwcam.env("BMW_LIVE_INTERVAL", "5")))
    p.add_argument("--image", default=DEFAULT_IMAGE)
    p.add_argument("--dir", help="watch a plain directory instead of snapshots of --image (testing)")
    p.add_argument("--composed-root", default=DEFAULT_COMPOSED)
    p.add_argument("--accel", choices=("auto", "rkmpp", "rkmpp-enc", "software"))
    p.add_argument("--once", action="store_true",
                   help="exit once at least one recording has been handled and nothing is left to do")
    p.add_argument("--duration", type=float, help="stop after this many seconds")
    p.add_argument("--plain", action="store_true", help="log lines without timestamps")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("status", help="show recordings being composed")
    p.set_defaults(func=cmd_status)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
