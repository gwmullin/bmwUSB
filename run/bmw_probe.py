#!/usr/bin/env python3
"""bmw_probe - observe how the car writes dashcam files to the emulated drive.

Goal: find out whether recordings can be tailed (re-encoded while the car is
still writing them) and how.  Questions this answers:

  * Do files appear when recording starts, or only when finished?
  * Does the directory entry's size grow while recording, jump straight to
    the final size (preallocation), or stay 0 until close?
  * Where does the MP4 index (moov) live: written at close at the end
    (classic), at the start (reserved space / faststart), or is the file
    fragmented (moof boxes as it goes)?
  * Is the header rewritten in place during recording?
  * Segment lengths, camera start skew, when the car connects/disconnects
    USB, how fast it writes, whether it deletes/renames files itself.

How it works (image mode, the default): every --interval seconds it takes a
copy-on-write reflink of /backingfiles/cam_disk.bin (like make_snapshot.sh,
so the image the car is writing is never mounted on the Pi), mounts the
copy read-only, walks every file, records changes, then drops the copy.
A 1 Hz sampler logs the USB mass-storage thread's write counters and the
UDC (USB device controller) state.

Directory mode (--dir PATH) walks a plain directory instead; use it with
tools/bmw_fake_recorder.py to test, or on a drive the car wrote to.

Output: a session directory containing
    polls.jsonl    one line per poll (timings, file count, filesystem free)
    events.jsonl   one line per file change (new/grow/modify/remove/rename)
    gadget.jsonl   1 Hz USB gadget write rate and UDC state changes
    partials/      optional copies of in-progress files (--save-partials)
    summary.txt    analysis report, written when the probe stops

Usage:
    bmw_probe.py run [--interval 5] [--save-partials 2000] [--duration 3600]
    bmw_probe.py analyze SESSION_DIR [--json]
    bmw_probe.py list
"""

import argparse
import datetime
import fcntl
import glob
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bmwcam  # noqa: E402

DEFAULT_IMAGE = "/backingfiles/cam_disk.bin"
DEFAULT_BASE = "/backingfiles/bmwprobe"
HEAD_BYTES = 64 * 1024


def now():
    return time.time(), time.monotonic()


LOG_FILE = None


def log(*parts):
    line = " ".join([datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "bmw_probe:", *map(str, parts)])
    print(line, file=sys.stderr, flush=True)
    if LOG_FILE:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")


class JsonlWriter:
    def __init__(self, path):
        self.f = open(path, "a", buffering=1)
        self.lock = threading.Lock()

    def write(self, rec):
        with self.lock:
            self.f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def sync(self):
        with self.lock:
            self.f.flush()
            os.fsync(self.f.fileno())

    def close(self):
        self.sync()
        self.f.close()


# ---------------------------------------------------------------------------
# Snapshot sources
# ---------------------------------------------------------------------------

class DirSource:
    def __init__(self, path):
        self.path = path

    def acquire(self):
        return self.path, 0.0

    def release(self):
        pass

    def cleanup(self):
        pass


class ImageSource:
    """Reflink snapshot of the cam disk image, mounted read-only."""

    def __init__(self, image, workdir):
        self.image = image
        self.workdir = workdir
        self.snap = os.path.join(workdir, "snap.bin")
        self.mnt = os.path.join(workdir, "mnt")
        self.mount_args = None
        os.makedirs(self.mnt, exist_ok=True)
        self.cleanup()

    def _mount_args(self):
        out = subprocess.run(["sfdisk", "-l", "-q", "-o", "START", self.snap],
                             capture_output=True, text=True, check=True).stdout.split()
        offset = int(out[-1]) * 512 if out and out[-1].isdigit() else 0
        fstype = subprocess.run(["blkid", "--probe", "-o", "value", "-s", "TYPE",
                                 "--offset", str(offset), self.snap],
                                capture_output=True, text=True).stdout.strip() or "auto"
        opts = f"ro,offset={offset}"
        if fstype == "vfat":
            opts += ",utf8"
        return ["mount", "-t", fstype, "-o", opts]

    def acquire(self):
        t0 = time.monotonic()
        if os.path.exists(self.snap):
            os.unlink(self.snap)
        r = subprocess.run(["cp", "--reflink=always", self.image, self.snap], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"reflink copy failed (is {os.path.dirname(self.image)} XFS/btrfs?): "
                               f"{r.stderr.strip()}")
        if self.mount_args is None:
            self.mount_args = self._mount_args()
            log("mounting snapshots with:", " ".join(self.mount_args))
        r = subprocess.run(self.mount_args + [self.snap, self.mnt], capture_output=True, text=True)
        if r.returncode:
            # No fsck on probe snapshots (too slow every few seconds). vfat and
            # exfat mount read-only even when dirty, so a failure here is
            # unusual; the poll is logged as an error and the next one retries.
            raise RuntimeError(f"mount failed: {r.stderr.strip()}")
        return self.mnt, time.monotonic() - t0

    def release(self):
        subprocess.run(["umount", self.mnt], capture_output=True)
        if os.path.exists(self.snap):
            os.unlink(self.snap)

    def cleanup(self):
        # leftovers from a power cut mid-poll
        if os.path.ismount(self.mnt):
            subprocess.run(["umount", "-l", self.mnt], capture_output=True)
        if os.path.exists(self.snap):
            os.unlink(self.snap)


# ---------------------------------------------------------------------------
# Gadget sampler
# ---------------------------------------------------------------------------

def udc_state():
    states = {}
    for p in glob.glob("/sys/class/udc/*/state"):
        try:
            states[p.split("/")[4]] = open(p).read().strip()
        except OSError:
            pass
    try:
        bound = open("/sys/kernel/config/usb_gadget/dashcam-usb/UDC").read().strip()
    except OSError:
        bound = None
    return states, bound


def gadget_io():
    """Sum /proc/<pid>/io for the mass-storage kernel thread(s)."""
    total_w = total_r = 0
    found = False
    for comm in glob.glob("/proc/[0-9]*/comm"):
        try:
            if open(comm).read().strip() != "file-storage":
                continue
            io = open(comm[:-4] + "io").read()
        except OSError:
            continue
        found = True
        for line in io.splitlines():
            k, _, v = line.partition(":")
            if k == "write_bytes":
                total_w += int(v)
            elif k == "read_bytes":
                total_r += int(v)
    return (total_w, total_r) if found else (None, None)


def gadget_sampler(writer, stop, period=1.0):
    prev = None
    prev_state = None
    idle_logged = False
    while not stop.wait(period):
        t, m = now()
        states, bound = udc_state()
        state = (tuple(sorted(states.items())), bound)
        if state != prev_state:
            writer.write({"t": t, "m": m, "kind": "udc", "udc": states, "bound": bound})
            prev_state = state
        w, r = gadget_io()
        if w is None:
            if not idle_logged:
                writer.write({"t": t, "m": m, "kind": "io", "active": False})
                idle_logged = True
            prev = None
            continue
        idle_logged = False
        if prev is not None:
            dw, dr = w - prev[0], r - prev[1]
            # only log seconds with activity, plus a heartbeat every 60 s
            if dw or dr or int(m) % 60 == 0:
                writer.write({"t": t, "m": m, "kind": "io", "dw": dw, "dr": dr, "w": w, "r": r})
        prev = (w, r)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

def head_hash(path):
    """Hash of the first 64 KB, and whether the file looks like an MP4."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD_BYTES)
    except OSError:
        return None, False
    return hashlib.sha1(head).hexdigest()[:16], head[4:8] == b"ftyp"


def mp4_summary(path):
    try:
        r = bmwcam.inspect_mp4(path)
    except (OSError, ValueError, IndexError, Exception) as e:  # never let a parse error stop the probe
        return {"error": str(e)}
    out = {k: r[k] for k in ("moov", "moov_before_mdat", "fragmented", "moof_count", "mdat_open",
                             "truncated", "complete", "tail_zero", "mfra")}
    # A fragmented MP4 is playable after every fragment, so "complete" says
    # nothing about whether the car has finished it; the closing mfra does.
    out["finished"] = r["complete"] and (r["mfra"] or not r["fragmented"])
    out["layout"] = [b["type"] + ("*" if b.get("flags") else "") for b in r["boxes"]]
    if r.get("boxes_omitted"):
        out["layout"].append(f"...+{r['boxes_omitted']}")
    vids = [t for t in r["tracks"] if t.get("handler") == "vide"]
    if vids:
        v = vids[0]
        out["video"] = {k: v.get(k) for k in ("codec", "width", "height", "fps", "duration_s")}
    out["tracks"] = [t.get("handler") for t in r["tracks"]]
    return out


def walk(root):
    files = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            files[os.path.relpath(p, root)] = (st.st_size, st.st_mtime)
    return files


class Probe:
    def __init__(self, args):
        global LOG_FILE
        self.args = args
        os.makedirs(args.base, exist_ok=True)
        self.lockf = open(os.path.join(args.base, "probe.lock"), "w")
        try:
            fcntl.flock(self.lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"another bmw_probe is already running (lock {args.base}/probe.lock)")
        # The board has no RTC: after a power cut the clock restarts from the
        # last saved time, so the same stamp can come up again. Never reuse a
        # session directory, or runs from different boots get mixed up.
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.session = args.session
        if not self.session:
            base = os.path.join(args.base, "sessions", stamp)
            self.session, n = base, 1
            while os.path.exists(self.session):
                n += 1
                self.session = f"{base}-{n}"
        os.makedirs(self.session, exist_ok=True)
        LOG_FILE = os.path.join(self.session, "probe.log")
        if args.dir:
            self.source = DirSource(args.dir)
        else:
            if os.geteuid() != 0:
                sys.exit("image mode needs root (mount); run with sudo or use --dir")
            self.source = ImageSource(args.image, os.path.join(args.base, "work"))
        self.polls = JsonlWriter(os.path.join(self.session, "polls.jsonl"))
        self.events = JsonlWriter(os.path.join(self.session, "events.jsonl"))
        self.gadget = JsonlWriter(os.path.join(self.session, "gadget.jsonl"))
        self.state = {}              # rel -> dict(size, mtime, head, complete)
        self.partial_budget = args.save_partials * 1e6
        self.partial_used = 0
        self.saved = {}              # rel -> "partial" | "final"
        self.stop = threading.Event()

    def meta(self):
        args = {k: v for k, v in vars(self.args).items() if k != "func"}
        info = {"started": datetime.datetime.now().isoformat(), "args": args,
                "host": os.uname().nodename, "kernel": os.uname().release}
        try:
            info["board"] = open("/sys/firmware/devicetree/base/model").read().strip("\0\n")
        except OSError:
            pass
        with open(os.path.join(self.session, "meta.json"), "w") as f:
            json.dump(info, f, indent=1)

    def save_copy(self, root, rel, size, poll, kind):
        if self.partial_used + size > self.partial_budget:
            return
        dst = os.path.join(self.session, "partials", rel.replace("/", "__") + f".poll{poll:05d}.{kind}")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copyfile(os.path.join(root, rel), dst)
            self.partial_used += size
            self.saved[rel] = kind
        except OSError as e:
            log(f"couldn't save {rel}: {e}")

    def poll(self, n):
        t, m = now()
        try:
            root, snap_s = self.source.acquire()
        except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
            self.polls.write({"t": t, "m": m, "poll": n, "error": str(e)})
            log(f"poll {n}: {e}")
            self.source.cleanup()
            return
        try:
            w0 = time.monotonic()
            files = walk(root)
            vfs = os.statvfs(root)
            changes = 0
            seen_new = []
            removed = set(self.state) - set(files)
            for rel, (size, mtime) in files.items():
                prev = self.state.get(rel)
                if prev and prev["size"] == size and prev["mtime"] == mtime:
                    prev["stable"] += 1
                    # capture a final copy of anything we saved mid-write
                    if prev["stable"] == 2 and self.saved.get(rel) == "partial":
                        self.save_copy(root, rel, size, n, "final")
                    continue
                path = os.path.join(root, rel)
                head, is_mp4 = head_hash(path)
                rec = {"t": t, "m": m, "poll": n, "path": rel, "size": size, "mtime": mtime, "head": head}
                clip = bmwcam.parse_clip(rel)
                if clip:
                    rec["bmw"] = {"stamp": clip.stamp, "type": clip.event_type, "camera": clip.camera}
                if is_mp4 or rel.lower().endswith((".mp4", ".mov")):
                    rec["mp4"] = mp4_summary(path)
                if prev is None:
                    rec["event"] = "new"
                    seen_new.append(rel)
                else:
                    rec["event"] = "grow" if size != prev["size"] else "modify"
                    rec["prev_size"] = prev["size"]
                    # only meaningful once both versions cover the whole hashed prefix
                    if prev["size"] >= HEAD_BYTES and size >= HEAD_BYTES:
                        rec["head_changed"] = head != prev["head"]
                self.events.write(rec)
                changes += 1
                mp4 = rec.get("mp4", {})
                complete = mp4.get("finished", mp4.get("complete", True))
                self.state[rel] = {"size": size, "mtime": mtime, "head": head, "stable": 0}
                if (self.partial_budget and "mp4" in rec and rel not in self.saved
                        and size and not complete):
                    self.save_copy(root, rel, size, n, "partial")
            for rel in sorted(removed):
                prev = self.state.pop(rel)
                rec = {"t": t, "m": m, "poll": n, "event": "remove", "path": rel, "size": prev["size"]}
                # rename heuristic: a file that appeared this poll with the same
                # first 64 KB and at least the size we last saw (the old name may
                # have kept growing after our previous look at it)
                for new in seen_new:
                    s = self.state[new]
                    if s["head"] == prev["head"] and s["size"] >= prev["size"] >= HEAD_BYTES:
                        rec = {"t": t, "m": m, "poll": n, "event": "rename", "path": rel, "to": new,
                               "size": prev["size"]}
                        break
                self.events.write(rec)
                changes += 1
            self.polls.write({"t": t, "m": m, "poll": n, "snap_s": round(snap_s, 3),
                              "walk_s": round(time.monotonic() - w0, 3), "files": len(files),
                              "changes": changes, "fs_free": vfs.f_bavail * vfs.f_frsize,
                              "fs_total": vfs.f_blocks * vfs.f_frsize})
            if changes:
                log(f"poll {n}: {changes} change(s), {len(files)} files, "
                    f"{vfs.f_bavail * vfs.f_frsize / 1e9:.2f} GB free, snapshot {snap_s:.2f}s")
        finally:
            self.source.release()
            self.events.sync()
            self.polls.sync()

    def run(self):
        self.meta()
        log(f"session {self.session}")
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: self.stop.set())
        sampler = threading.Thread(target=gadget_sampler, args=(self.gadget, self.stop), daemon=True)
        sampler.start()
        start = time.monotonic()
        n = 0
        try:
            while not self.stop.is_set():
                self.poll(n)
                n += 1
                if self.args.duration and time.monotonic() - start >= self.args.duration:
                    break
                self.stop.wait(self.args.interval)
        finally:
            self.stop.set()
            sampler.join(timeout=3)
            self.source.cleanup()
            for w in (self.polls, self.events, self.gadget):
                w.close()
            report = analyze(self.session)
            with open(os.path.join(self.session, "summary.txt"), "w") as f:
                f.write(format_report(report))
            with open(os.path.join(self.session, "summary.json"), "w") as f:
                json.dump(report, f, indent=1, default=str)
            log(f"stopped after {n} poll(s); report in {self.session}/summary.txt")


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def read_jsonl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass            # truncated last line after power loss
    return out


def analyze(session):
    events = read_jsonl(os.path.join(session, "events.jsonl"))
    polls = read_jsonl(os.path.join(session, "polls.jsonl"))
    gadget = read_jsonl(os.path.join(session, "gadget.jsonl"))
    good_polls = [p for p in polls if "error" not in p]
    interval = None
    if len(good_polls) > 1:
        gaps = sorted(b["m"] - a["m"] for a, b in zip(good_polls, good_polls[1:]))
        interval = round(gaps[len(gaps) // 2], 2)
    first_poll = good_polls[0]["poll"] if good_polls else 0

    files = {}
    for e in events:
        if e["event"] in ("remove", "rename"):
            f = files.get(e["path"])
            if f:
                f["removed"] = e["m"]
                if e["event"] == "rename":
                    f["renamed_to"] = e["to"]
            continue
        f = files.setdefault(e["path"], {
            "path": e["path"], "first_m": e["m"], "first_poll": e["poll"], "first_size": e["size"],
            "present_at_start": e["poll"] == first_poll, "sizes": [], "head_changes": 0,
            "bmw": e.get("bmw"), "mp4_first": e.get("mp4"), "complete_at": None})
        f["sizes"].append((round(e["m"] - f["first_m"], 2), e["size"]))
        f["last_m"] = e["m"]
        f["mp4_last"] = e.get("mp4")
        if e.get("head_changed"):
            f["head_changes"] += 1
        mp4 = e.get("mp4") or {}
        if mp4.get("finished", mp4.get("complete")) and f["complete_at"] is None:
            f["complete_at"] = round(e["m"] - f["first_m"], 2)

    per_file = []
    for f in files.values():
        sizes = f["sizes"]
        grows = len(sizes) - 1
        span = sizes[-1][0] - sizes[0][0]
        rate = (sizes[-1][1] - sizes[0][1]) / span if span > 0 else None
        mf, ml = f["mp4_first"] or {}, f["mp4_last"] or {}
        per_file.append({
            "path": f["path"], "bmw": f["bmw"], "present_at_start": f["present_at_start"],
            "first_size": f["first_size"], "final_size": sizes[-1][1], "updates": grows,
            "growth_bytes_per_s": round(rate) if rate else None, "write_span_s": round(span, 1),
            "complete_at_s": f["complete_at"], "head_rewrites": f["head_changes"],
            "first_layout": mf.get("layout"), "final_layout": ml.get("layout"),
            "first_complete": mf.get("finished", mf.get("complete")), "first_tail_zero": mf.get("tail_zero"),
            "first_mdat_open": mf.get("mdat_open"),
            "final_moov_before_mdat": ml.get("moov_before_mdat"), "fragmented": ml.get("fragmented"),
            "video": ml.get("video"), "removed": "removed" in f, "renamed_to": f.get("renamed_to"),
        })
    per_file.sort(key=lambda x: x["path"])

    # Files created during the session tell us how the car writes
    fresh = [x for x in per_file if not x["present_at_start"] and x["path"].lower().endswith(".mp4")]
    obs = []

    def frac(pred, pool):
        return sum(1 for x in pool if pred(x)), len(pool)

    if not fresh:
        obs.append("No MP4 files were created during the session. Make sure the car was recording "
                   "(start a Manual recording) while the probe ran.")
    else:
        n_grow, tot = frac(lambda x: x["updates"] > 0 and x["final_size"] > x["first_size"], fresh)
        n_zero0, _ = frac(lambda x: x["first_size"] == 0, fresh)
        n_prealloc, _ = frac(lambda x: x["first_tail_zero"] and x["first_size"]
                             and x["final_size"] == x["first_size"], fresh)
        n_done, _ = frac(lambda x: x["first_complete"], fresh)
        if n_grow:
            obs.append(f"{n_grow}/{tot} new files were seen growing across polls: the directory entry "
                       "size is updated while recording, so size-based tailing is possible.")
        if n_zero0:
            obs.append(f"{n_zero0}/{tot} new files were first seen with size 0 (entry created at start, "
                       "size updated later).")
        if n_prealloc:
            obs.append(f"{n_prealloc}/{tot} new files appeared at full size with a zero-filled tail: "
                       "the car preallocates; track the write position by content, not size.")
        if n_done == tot:
            obs.append("Every new file was already a complete MP4 the first time it was seen: the car "
                       "either writes quickly then closes, or only exposes files when finished. Compare "
                       "file sizes with the fs_free trend and gadget write activity below; try a shorter "
                       "--interval.")
        n_frag, _ = frac(lambda x: x["fragmented"], fresh)
        n_start, _ = frac(lambda x: x["final_moov_before_mdat"] and not x["fragmented"], fresh)
        n_end, _ = frac(lambda x: x["final_moov_before_mdat"] is False and not x["fragmented"], fresh)
        if n_frag:
            obs.append(f"{n_frag}/{tot} files are fragmented MP4 (moof boxes): fragments can be decoded "
                       "as they land, which makes near-realtime tailing straightforward.")
        if n_start:
            obs.append(f"{n_start}/{tot} files have moov before mdat (reserved/faststart header).")
        if n_end:
            obs.append(f"{n_end}/{tot} files have moov after mdat (classic: index written at close). "
                       "Tailing would need to parse raw mdat NAL units using the codec config "
                       "(SPS/PPS) from a previous complete file of the same camera.")
        n_open, _ = frac(lambda x: x["first_mdat_open"], fresh)
        if n_open:
            obs.append(f"{n_open}/{tot} files had an open-ended/unfinished mdat while being written.")
        n_rw, _ = frac(lambda x: x["head_rewrites"], fresh)
        if n_rw:
            obs.append(f"{n_rw}/{tot} files had their first 64 KB rewritten after creation "
                       "(header patched in place).")
        spans = sorted(x["write_span_s"] for x in fresh if x["updates"])
        if spans:
            obs.append(f"Observed write span per file: median {spans[len(spans) // 2]}s "
                       f"(lower bound; polls every ~{interval or '?'}s).")
        rates = sorted(x["growth_bytes_per_s"] for x in fresh if x["growth_bytes_per_s"])
        if rates:
            obs.append(f"Growth rate per file: median {rates[len(rates) // 2] / 1e6:.2f} MB/s.")

    removed = [x for x in per_file if x["removed"] and not x["renamed_to"]]
    renamed = [x for x in per_file if x["renamed_to"]]
    if removed:
        obs.append(f"{len(removed)} file(s) were deleted during the session (car-side loop "
                   "recording or cleanup?).")
    if renamed:
        obs.append(f"{len(renamed)} file(s) appear to have been renamed, e.g. "
                   f"{renamed[0]['path']} -> {renamed[0]['renamed_to']}.")

    # camera start skew and segment lengths, from first-seen times
    groups = {}
    for x in fresh:
        if x["bmw"]:
            groups.setdefault((x["bmw"]["type"], x["bmw"]["stamp"]), []).append(x)
    types = sorted({x["bmw"]["type"] for x in per_file if x["bmw"]})
    if types:
        obs.append("Event types seen in filenames: " + ", ".join(types))
    unknown = sorted({os.path.splitext(x["path"])[1].lower() or x["path"] for x in per_file
                      if not x["bmw"] and not x["present_at_start"]})
    if unknown:
        obs.append("Other new files (not matching the BMW clip pattern): " + ", ".join(unknown[:10]))
    stamps = sorted({datetime.datetime.strptime(s, "%Y-%m-%d_%H-%M-%S") for (_, s) in groups})
    if len(stamps) > 1:
        gaps = sorted((b - a).total_seconds() for a, b in zip(stamps, stamps[1:]))
        obs.append(f"Gap between consecutive recordings (filename stamps): min {gaps[0]:.0f}s, "
                   f"median {gaps[len(gaps) // 2]:.0f}s, max {gaps[-1]:.0f}s.")
    durs = sorted(x["video"]["duration_s"] for x in fresh if x.get("video") and x["video"].get("duration_s"))
    if durs:
        obs.append(f"Clip durations from MP4 headers: min {durs[0]}s, median {durs[len(durs) // 2]}s, "
                   f"max {durs[-1]}s.")
    vids = {(v["codec"], v["width"], v["height"], v["fps"]) for x in fresh if (v := x.get("video"))}
    if vids:
        obs.append("Video streams: " + "; ".join(f"{c} {w}x{h} @ {fps or '?'} fps" for c, w, h, fps in sorted(
            vids, key=str)))

    # filesystem free-space trend and gadget activity
    if len(good_polls) > 1:
        drop = good_polls[0]["fs_free"] - good_polls[-1]["fs_free"]
        visible = sum(x["final_size"] - (x["first_size"] if x["present_at_start"] else 0) for x in per_file)
        obs.append(f"Filesystem free space dropped by {drop / 1e6:.1f} MB while visible file sizes "
                   f"grew by {visible / 1e6:.1f} MB.")
    io = [g for g in gadget if g.get("kind") == "io" and "dw" in g]
    total_w = sum(g["dw"] for g in io)
    active = [g for g in io if g["dw"] > 0]
    if io:
        peak = max(g["dw"] for g in io)
        obs.append(f"USB gadget: {total_w / 1e6:.1f} MB written by the car, active in {len(active)} "
                   f"one-second samples, peak {peak / 1e6:.2f} MB/s.")
    elif gadget:
        obs.append("USB gadget: no mass-storage writes were observed (gadget not connected?).")
    udc = [g for g in gadget if g.get("kind") == "udc"]
    if len(udc) > 1:
        obs.append(f"UDC state changed {len(udc) - 1} time(s): "
                   + " -> ".join(",".join(v for v in g["udc"].values()) or "none" for g in udc[:8]))

    errors = [p for p in polls if "error" in p]
    if errors:
        obs.append(f"{len(errors)} poll(s) failed, first error: {errors[0]['error']}")
    snaps = sorted(p["snap_s"] for p in good_polls)
    return {"session": session, "polls": len(polls), "poll_errors": len(errors),
            "interval_s": interval,
            "snapshot_s_median": snaps[len(snaps) // 2] if snaps else None,
            "observations": obs, "files": per_file}


def format_report(r):
    lines = [f"bmw_probe report for {r['session']}",
             f"{r['polls']} polls (~{r['interval_s']}s apart, {r['poll_errors']} failed), "
             f"median snapshot+mount time {r['snapshot_s_median']}s", "", "Observations:"]
    lines += [f"  - {o}" for o in r["observations"]]
    lines += ["", "Files created or changed during the session:"]
    for f in r["files"]:
        if f["present_at_start"] and not f["updates"] and not f["removed"]:
            continue
        flags = []
        if f["present_at_start"]:
            flags.append("pre-existing")
        if f["removed"]:
            flags.append(f"renamed->{f['renamed_to']}" if f["renamed_to"] else "deleted")
        if f["head_rewrites"]:
            flags.append(f"header rewritten x{f['head_rewrites']}")
        lines.append(f"  {f['path']}")
        lines.append(f"      size {f['first_size']} -> {f['final_size']} over {f['updates']} update(s) "
                     f"/ {f['write_span_s']}s"
                     + (f", complete after {f['complete_at_s']}s" if f["complete_at_s"] is not None else "")
                     + (f"  [{', '.join(flags)}]" if flags else ""))
        if f["first_layout"] or f["final_layout"]:
            lines.append(f"      boxes first: {' '.join(f['first_layout'] or [])}   "
                         f"final: {' '.join(f['final_layout'] or [])}")
    return "\n".join(lines) + "\n"


def cmd_analyze(args):
    r = analyze(args.session)
    if args.json:
        print(json.dumps(r, indent=1, default=str))
    else:
        sys.stdout.write(format_report(r))
    return 0


def cmd_list(args):
    for d in sorted(glob.glob(os.path.join(args.base, "sessions", "*"))):
        n = len(read_jsonl(os.path.join(d, "polls.jsonl")))
        done = os.path.exists(os.path.join(d, "summary.txt"))
        print(f"{d}  {n} polls  {'finished' if done else 'running/interrupted'}")
    return 0


def cmd_run(args):
    Probe(args).run()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=os.environ.get("BMW_PROBE_DIR", DEFAULT_BASE),
                    help=f"where sessions and the work snapshot live (default {DEFAULT_BASE})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="start probing")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--image", default=DEFAULT_IMAGE, help="cam disk image to snapshot")
    src.add_argument("--dir", help="walk this directory instead of snapshotting an image")
    p.add_argument("--interval", type=float, default=float(os.environ.get("BMW_PROBE_INTERVAL", "5")),
                   help="seconds between polls (default 5)")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = until killed)")
    p.add_argument("--save-partials", type=float, default=0, metavar="MB",
                   help="save copies of in-progress MP4s (and their finished versions) up to MB total")
    p.add_argument("--session", help="session directory (default <base>/sessions/<timestamp>)")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("analyze", help="summarize a session")
    p.add_argument("session")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_analyze)
    p = sub.add_parser("list", help="list sessions")
    p.set_defaults(func=cmd_list)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
