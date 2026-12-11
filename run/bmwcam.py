#!/usr/bin/env python3
"""bmwcam - BMW Drive Recorder clip tooling for Dashcam USB.

The BMW Drive Recorder writes one file per camera per recording, e.g.

    2026-10-07_08-27-18_Manual_Camera_Left.mp4
    <date>_____<time>___<type>_Camera_<position>.mp4

Positions are Front, Rear, Left and Right; each one is optional (the driver
chooses which cameras record).  <type> is "Manual" for a manually started
recording; the car also records on theft attempts and accidents (the exact
type strings for those are still to be confirmed against real footage, so any
token is accepted and passed through).

This module groups the per-camera files of one recording into a "clip set"
and re-encodes the set into a single H.265 video: a 2x2 grid when 3 or 4
cameras are present, side by side for 2, and a plain re-encode for 1.

On the Radxa Zero 3W (RK3566) the hardware path uses the Rockchip MPP
decoder/encoder and the RGA scaler through ffmpeg-rockchip
(https://github.com/nyanmisaka/ffmpeg-rockchip).  When those aren't available
it falls back to libx265 (slow on the A55 cores; disabled for the automatic
archive step unless BMW_COMPOSE_ALLOW_SOFTWARE=true).

Subcommands:
    scan DIR...           list the clip sets found under DIR(s)
    inspect FILE...       dump MP4 box structure (works on partial files)
    compose PATH... -o D  build composites for the clip sets in PATH(s)
    compose-list ...      archiveloop entry point (see run/archiveloop)
    weblist               JSON list of recordings for the web viewer
    doctor                check ffmpeg / MPP / RGA support and benchmark

Only the Python standard library is used; ffmpeg/ffprobe must be on PATH
(or set BMW_FFMPEG / BMW_FFPROBE).
"""

import argparse
import datetime
import fcntl
import json
import os
import re
import shlex
import struct
import subprocess
import sys
import tempfile
import time

CAMERAS = ("Front", "Rear", "Left", "Right")

# date _ time _ type _Camera_ position .mp4   (type may itself contain "_")
FILENAME_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})_(?P<time>\d{2}-\d{2}-\d{2})_"
    r"(?P<type>.+?)_Camera_(?P<camera>front|rear|left|right)\.mp4$",
    re.IGNORECASE,
)

COMPOSITE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})_(?P<time>\d{2}-\d{2}-\d{2})_(?P<type>.+?)_Composite\.mp4$")

# Same pattern for find(1) -regextype posix-extended -iregex (whole path).
FIND_REGEX = (r".*/[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_"
              r"[^/]+_Camera_(Front|Rear|Left|Right)\.mp4")

DEFAULT_LAYOUT = "Front,Rear;Left,Right"


def env(name, default=None):
    value = os.environ.get(name)
    return default if value in (None, "") else value


# Logging. log() lines go to stderr (archiveloop appends them to
# archiveloop.log) and to BMW_LOG_FILE (/mutable/bmw.log on the device, the
# "BMW Log" in the web UI). detail() lines only go to BMW_LOG_FILE, or to
# stderr when it isn't set (on the command line), so archiveloop.log stays
# readable.

def log_stamp():
    """Like date(1)'s default output, as archiveloop's log lines use."""
    return time.strftime("%a %b %e %H:%M:%S %Z %Y")


def rotate_log(path, max_bytes=None):
    """Keep the newest half of path once it's bigger than BMW_LOG_MAX_BYTES."""
    if max_bytes is None:
        try:
            max_bytes = int(env("BMW_LOG_MAX_BYTES", "2000000"))
        except ValueError:
            max_bytes = 2000000
    try:
        if os.path.getsize(path) <= max_bytes:
            return
        with open(path, "rb") as f:
            f.seek(-(max_bytes // 2), os.SEEK_END)
            tail = f.read()
        tail = tail[tail.find(b"\n") + 1:]       # drop the partial first line
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(tail)
        os.replace(tmp, path)
    except OSError:
        pass


def append_log_file(line):
    """Append one line to BMW_LOG_FILE, if set. Never raises."""
    path = env("BMW_LOG_FILE")
    if not path:
        return False
    try:
        with open(path, "a") as f:
            f.write(line + "\n")
    except OSError:
        return False
    rotate_log(path)
    return True


def _join(parts):
    return " ".join(str(p) for p in parts)


def log(*parts):
    line = f"{log_stamp()}: bmwcam: {_join(parts)}"
    print(line, file=sys.stderr, flush=True)
    append_log_file(line)


def detail(*parts):
    line = f"{log_stamp()}: bmwcam: {_join(parts)}"
    if not append_log_file(line):
        print(line, file=sys.stderr, flush=True)


def mb(nbytes):
    return f"{(nbytes or 0) / 1e6:.1f} MB"


def file_mb(path):
    try:
        return mb(os.path.getsize(path))
    except OSError:
        return "missing"


def describe_info(info):
    """One-line summary of an ffprobe() result for the log."""
    if not info.get("width"):
        return "unreadable"
    fps = info.get("fps")
    dur = info.get("duration")
    return (f"{info['width']}x{info['height']} {info.get('codec') or '?'}"
            + (f" {fps:g}fps" if fps else "")
            + (f" {dur:.1f}s" if dur else "")
            + (" +audio" if info.get("has_audio") else ""))


# ---------------------------------------------------------------------------
# Filenames and grouping
# ---------------------------------------------------------------------------

class Clip:
    __slots__ = ("path", "rel", "start", "event_type", "camera", "stamp")

    def __init__(self, path, rel, start, event_type, camera, stamp):
        self.path = path            # path used to open the file
        self.rel = rel              # path as given (e.g. relative to an archive root)
        self.start = start          # datetime from the filename (car local time)
        self.event_type = event_type
        self.camera = camera        # one of CAMERAS
        self.stamp = stamp          # "YYYY-MM-DD_HH-MM-SS" as in the filename

    def __repr__(self):
        return f"Clip({self.stamp} {self.event_type} {self.camera})"


def parse_clip(path, rel=None):
    """Return a Clip for a BMW-named file, or None if the name doesn't match."""
    m = FILENAME_RE.match(os.path.basename(path))
    if not m:
        return None
    try:
        start = datetime.datetime.strptime(m["date"] + "_" + m["time"], "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None
    camera = m["camera"].capitalize()
    return Clip(path, rel if rel is not None else path, start, m["type"], camera,
                m["date"] + "_" + m["time"])


class ClipSet:
    """All camera files belonging to one recording."""

    def __init__(self, event_type):
        self.event_type = event_type
        self.clips = {}             # camera -> Clip

    @property
    def start(self):
        return min(c.start for c in self.clips.values())

    @property
    def stamp(self):
        return min(self.clips.values(), key=lambda c: c.start).stamp

    @property
    def cameras(self):
        return [c for c in CAMERAS if c in self.clips]

    def offset(self, camera):
        """Seconds this camera started after the earliest camera of the set."""
        return (self.clips[camera].start - self.start).total_seconds()

    def output_relpath(self):
        date = self.stamp[:10]
        return f"BMWComposed/{self.event_type}/{date}/{self.stamp}_{self.event_type}_Composite.mp4"

    def __repr__(self):
        return f"ClipSet({self.stamp} {self.event_type} {'+'.join(self.cameras)})"


def group_clips(clips, tolerance=None):
    """Group clips into ClipSets.

    Files of the same event type whose filename timestamps are within
    `tolerance` seconds of the set's first file belong together, as long as
    the camera isn't already in the set (cameras may not start in exactly
    the same second).
    """
    if tolerance is None:
        tolerance = float(env("BMW_GROUP_TOLERANCE", "2"))
    sets = []
    open_sets = {}                  # event_type -> current ClipSet
    for clip in sorted(clips, key=lambda c: (c.event_type.lower(), c.start, CAMERAS.index(c.camera))):
        key = clip.event_type.lower()
        cur = open_sets.get(key)
        if (cur is None or clip.camera in cur.clips
                or (clip.start - cur.start).total_seconds() > tolerance):
            cur = ClipSet(clip.event_type)
            sets.append(cur)
            open_sets[key] = cur
        cur.clips[clip.camera] = clip
    sets.sort(key=lambda s: (s.start, s.event_type))
    return sets


def find_clips(paths):
    """Find BMW-named files under the given files/directories."""
    clips = []
    for p in paths:
        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p, followlinks=True):
                dirnames.sort()
                for name in sorted(filenames):
                    c = parse_clip(os.path.join(dirpath, name))
                    if c:
                        clips.append(c)
        else:
            c = parse_clip(p)
            if c:
                clips.append(c)
    return clips


# ---------------------------------------------------------------------------
# MP4 structure inspection (no ffprobe needed; tolerant of partial files)
# ---------------------------------------------------------------------------

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf",
              b"mvex", b"moof", b"traf", b"udta"}


def _fourcc(t):
    try:
        s = t.decode("ascii")
        if s.isprintable():
            return s
    except UnicodeDecodeError:
        pass
    return "0x" + t.hex()


def iter_boxes(read_at, start, end):
    """Yield (type, offset, size, header_len, flags) for boxes in [start, end).

    read_at(offset, n) returns up to n bytes.  flags is a set containing
    'open' (size field 0: runs to end of file, typical of a writer that will
    patch the size on close), 'truncated' (box extends past `end`) or
    'corrupt' (impossible size; iteration stops).
    """
    pos = start
    while pos + 8 <= end:
        hdr = read_at(pos, 16)
        if len(hdr) < 8:
            return
        size, typ = struct.unpack(">I4s", hdr[:8])
        hlen = 8
        flags = set()
        if size == 1:
            if len(hdr) < 16:
                yield typ, pos, end - pos, hlen, {"truncated"}
                return
            size = struct.unpack(">Q", hdr[8:16])[0]
            hlen = 16
        elif size == 0:
            size = end - pos
            flags.add("open")
        if size < hlen:
            yield typ, pos, end - pos, hlen, {"corrupt"}
            return
        if pos + size > end:
            flags.add("truncated")
        yield typ, pos, size, hlen, flags
        pos += size


def _parse_trak(buf, start, end):
    info = {}

    def rd(off, n):
        return buf[off:off + n]

    def walk(s, e):
        for typ, off, size, hlen, _ in iter_boxes(rd, s, e):
            body = off + hlen
            box_end = min(off + size, e)
            if typ in (b"mdia", b"minf", b"stbl"):
                walk(body, box_end)
            elif typ == b"tkhd":
                off_id = 20 if buf[body] == 1 else 12
                info["track_id"] = struct.unpack(">I", buf[body + off_id:body + off_id + 4])[0]
            elif typ == b"mdhd":
                ver = buf[body]
                if ver == 1:
                    ts, dur = struct.unpack(">IQ", buf[body + 20:body + 32])
                else:
                    ts, dur = struct.unpack(">II", buf[body + 12:body + 20])
                info["timescale"] = ts
                info["duration_s"] = round(dur / ts, 3) if ts else None
            elif typ == b"hdlr":
                info["handler"] = _fourcc(buf[body + 8:body + 12])
            elif typ == b"stsd":
                entry = body + 8
                if entry + 8 <= box_end:
                    info["codec"] = _fourcc(buf[entry + 4:entry + 8])
                    if info.get("handler") == "vide" and entry + 36 <= box_end:
                        w, h = struct.unpack(">HH", buf[entry + 32:entry + 36])
                        info["width"], info["height"] = w, h
            elif typ == b"stts":
                count = struct.unpack(">I", buf[body + 4:body + 8])[0]
                samples = 0
                p = body + 8
                for _ in range(count):
                    if p + 8 > box_end:
                        break
                    n, _delta = struct.unpack(">II", buf[p:p + 8])
                    samples += n
                    p += 8
                info["samples"] = samples

    walk(start, end)
    if info.get("handler") == "vide" and info.get("samples") and info.get("duration_s"):
        info["fps"] = round(info["samples"] / info["duration_s"], 3)
    return info


def _parse_moof(buf, trex):
    """Return {track_id: [sample_count, total_duration]} for one moof box body.

    Durations come from trun per-sample durations, else tfhd's default, else
    the moov's trex default."""
    out = {}
    for typ, off, size, hlen, _ in iter_boxes(lambda o, n: buf[o:o + n], 0, len(buf)):
        if typ != b"traf":
            continue
        track_id, default_dur = None, None
        samples = dur = 0
        for t2, o2, s2, h2, _ in iter_boxes(lambda o, n: buf[o:o + n], off + hlen, off + size):
            b = o2 + h2
            fl = int.from_bytes(buf[b + 1:b + 4], "big")
            if t2 == b"tfhd":
                track_id = struct.unpack(">I", buf[b + 4:b + 8])[0]
                p = b + 8
                if fl & 0x01:
                    p += 8      # base-data-offset
                if fl & 0x02:
                    p += 4      # sample-description-index
                if fl & 0x08:
                    default_dur = struct.unpack(">I", buf[p:p + 4])[0]
            elif t2 == b"trun":
                count = struct.unpack(">I", buf[b + 4:b + 8])[0]
                p = b + 8
                if fl & 0x01:
                    p += 4      # data-offset
                if fl & 0x04:
                    p += 4      # first-sample-flags
                per = 4 * bin(fl & 0xF00).count("1")
                if fl & 0x100:
                    for i in range(count):
                        dur += struct.unpack(">I", buf[p + i * per:p + i * per + 4])[0]
                else:
                    d = default_dur if default_dur is not None else trex.get(track_id, 0)
                    dur += count * d
                samples += count
        if track_id is not None:
            acc = out.setdefault(track_id, [0, 0])
            acc[0] += samples
            acc[1] += dur
    return out


def _parse_moov(buf, start, end, result, trex):
    for t2, o2, s2, h2, _ in iter_boxes(lambda o, n: buf[o:o + n], start, end):
        if t2 == b"mvex":
            result["fragmented"] = True
            for t3, o3, s3, h3, _ in iter_boxes(lambda o, n: buf[o:o + n], o2 + h2, o2 + s2):
                if t3 == b"trex":
                    b3 = o3 + h3
                    tid, _desc, ddur = struct.unpack(">III", buf[b3 + 4:b3 + 16])
                    trex[tid] = ddur
        elif t2 == b"mvhd":
            b = o2 + h2
            if buf[b] == 1:
                ts, dur = struct.unpack(">IQ", buf[b + 20:b + 32])
            else:
                ts, dur = struct.unpack(">II", buf[b + 12:b + 20])
            result["duration_s"] = round(dur / ts, 3) if ts else None
        elif t2 == b"trak":
            result["tracks"].append(_parse_trak(buf, o2 + h2, o2 + s2))


def inspect_mp4(path, max_moov=64 * 1024 * 1024):
    """Describe the top-level structure of a (possibly incomplete) MP4."""
    st = os.stat(path)
    size = st.st_size
    result = {"size": size, "boxes": [], "brand": None, "moov": False,
              "moov_before_mdat": None, "fragmented": False, "moof_count": 0,
              "mdat_open": False, "truncated": False, "complete": False,
              "tail_zero": False, "tracks": [], "mfra": False}
    if size == 0:
        return result
    with open(path, "rb") as f:
        def read_at(off, n):
            f.seek(off)
            return f.read(n)

        seen_mdat = False
        boxes = result["boxes"]
        trex = {}           # track_id -> default sample duration (fragmented files)
        frag = {}           # track_id -> [samples, duration] summed over moofs
        for typ, off, bsize, hlen, flags in iter_boxes(read_at, 0, size):
            name = _fourcc(typ)
            rec = {"type": name, "offset": off, "size": bsize}
            if flags:
                rec["flags"] = sorted(flags)
            # keep the record small for fragmented files: first 16 + last box
            if len(boxes) < 16:
                boxes.append(rec)
            else:
                result["boxes_omitted"] = result.get("boxes_omitted", 0) + 1
                result["last_box"] = rec
            if flags & {"truncated", "corrupt"}:
                result["truncated"] = True
            if typ == b"ftyp":
                result["brand"] = _fourcc(read_at(off + hlen, 4))
            elif typ == b"mdat":
                seen_mdat = True
                if flags & {"open", "truncated"}:
                    result["mdat_open"] = True
            elif typ == b"moof":
                result["moof_count"] += 1
                result["fragmented"] = True
                if "truncated" not in flags and bsize <= 1024 * 1024:
                    try:
                        for tid, (n, d) in _parse_moof(read_at(off + hlen, bsize - hlen), trex).items():
                            acc = frag.setdefault(tid, [0, 0])
                            acc[0] += n
                            acc[1] += d
                    except (struct.error, IndexError):
                        pass
            elif typ == b"mfra":
                result["mfra"] = True
            elif typ == b"moov":
                result["moov"] = True
                result["moov_before_mdat"] = not seen_mdat
                if "truncated" not in flags and bsize <= max_moov:
                    buf = read_at(off, bsize)
                    try:
                        _parse_moov(buf, hlen, bsize, result, trex)
                    except (struct.error, IndexError, ZeroDivisionError):
                        # malformed index: treat like a damaged/unfinished file
                        result["truncated"] = True
                        result["moov_error"] = True
        tail = read_at(max(0, size - 4096), 4096)
        result["tail_zero"] = bool(tail) and not tail.strip(b"\0")
    # Fragmented MP4 (the BMW Drive Recorder writes these): the moov carries
    # no samples, so the real length is the sum of the fragments.
    for tr in result["tracks"]:
        n_d = frag.get(tr.get("track_id"))
        if n_d and tr.get("timescale") and not tr.get("samples"):
            tr["samples"] = n_d[0]
            tr["duration_s"] = round(n_d[1] / tr["timescale"], 3)
            if tr.get("handler") == "vide" and tr["duration_s"]:
                tr["fps"] = round(n_d[0] / tr["duration_s"], 3)
    if not result.get("duration_s"):
        durs = [tr["duration_s"] for tr in result["tracks"] if tr.get("duration_s")]
        if durs:
            result["duration_s"] = max(durs)
    result["complete"] = result["moov"] and not result["truncated"] and not result["mdat_open"]
    return result


# ---------------------------------------------------------------------------
# ffmpeg capabilities
# ---------------------------------------------------------------------------

FFMPEG = env("BMW_FFMPEG", "ffmpeg")
FFPROBE = env("BMW_FFPROBE", "ffprobe")
_caps = None


def ffmpeg_caps():
    """Return {'encoders': set, 'decoders': set, 'filters': set, 'version': str}."""
    global _caps
    if _caps is not None:
        return _caps
    caps = {"encoders": set(), "decoders": set(), "filters": set(), "hwaccels": set(), "version": None}
    try:
        for kind in ("encoders", "decoders", "filters"):
            out = subprocess.run([FFMPEG, "-hide_banner", "-" + kind], capture_output=True,
                                 text=True, timeout=30).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and not line.startswith(" ="):
                    caps[kind].add(parts[1])
        out = subprocess.run([FFMPEG, "-hide_banner", "-hwaccels"], capture_output=True,
                             text=True, timeout=30).stdout
        caps["hwaccels"] = {l.strip() for l in out.splitlines()[1:] if l.strip()}
        out = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True, timeout=30).stdout
        caps["version"] = out.splitlines()[0] if out else None
    except (OSError, subprocess.SubprocessError) as e:
        caps["error"] = str(e)
    _caps = caps
    return caps


def choose_accel(requested=None):
    """Pick 'rkmpp' (MPP decode + RGA scale + MPP encode), 'rkmpp-enc'
    (software decode/scale, MPP encode) or 'software' (libx265)."""
    requested = requested or env("BMW_COMPOSE_ACCEL", "auto")
    caps = ffmpeg_caps()
    full = ("hevc_rkmpp" in caps["encoders"] and "scale_rkrga" in caps["filters"]
            and "rkmpp" in caps["hwaccels"])
    enc = "hevc_rkmpp" in caps["encoders"]
    if requested == "auto":
        return "rkmpp" if full else "rkmpp-enc" if enc else "software"
    if requested == "rkmpp" and not full:
        raise RuntimeError("rkmpp requested but ffmpeg lacks hevc_rkmpp/scale_rkrga/rkmpp hwaccel")
    if requested == "rkmpp-enc" and not enc:
        raise RuntimeError("rkmpp-enc requested but ffmpeg lacks hevc_rkmpp")
    if requested == "software" and "libx265" not in caps["encoders"]:
        raise RuntimeError("software requested but ffmpeg lacks libx265")
    return requested


def ffprobe(path):
    """Return basic stream info, falling back to inspect_mp4 if ffprobe fails."""
    info = {"width": None, "height": None, "fps": None, "duration": None,
            "codec": None, "has_audio": False}
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json",
                              "-show_streams", "-show_format", path],
                             capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        data = {}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and info["width"] is None:
            info["width"], info["height"] = s.get("width"), s.get("height")
            info["codec"] = s.get("codec_name")
            fr = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/0"
            try:
                n, d = (int(x) for x in fr.split("/"))
                info["fps"] = n / d if d else None
            except ValueError:
                pass
            if s.get("duration"):
                info["duration"] = float(s["duration"])
        elif s.get("codec_type") == "audio":
            info["has_audio"] = True
    if info["duration"] is None and data.get("format", {}).get("duration"):
        info["duration"] = float(data["format"]["duration"])
    if info["width"] is None:
        try:
            mp4 = inspect_mp4(path)
        except Exception:           # never let a damaged file stop the caller
            mp4 = {"tracks": []}
        for t in mp4["tracks"]:
            if t.get("handler") == "vide":
                info.update(width=t.get("width"), height=t.get("height"), fps=t.get("fps"),
                            duration=t.get("duration_s"), codec=t.get("codec"))
            elif t.get("handler") == "soun":
                info["has_audio"] = True
    return info


# ---------------------------------------------------------------------------
# Composite command
# ---------------------------------------------------------------------------

def parse_layout(spec=None):
    spec = spec or env("BMW_COMPOSE_LAYOUT", DEFAULT_LAYOUT)
    rows = [[c.strip().capitalize() for c in row.split(",") if c.strip()] for row in spec.split(";")]
    flat = [c for row in rows for c in row]
    if len(rows) != 2 or any(len(r) != 2 for r in rows) or sorted(flat) != sorted(CAMERAS):
        raise ValueError(f"layout must be 2 rows of 2 using each of {CAMERAS} once: {spec!r}")
    return rows


def _even(x):
    return max(2, int(x) // 2 * 2)


def tile_size(infos):
    spec = env("BMW_COMPOSE_TILE", "960x540").lower()
    if spec == "native":
        return (_even(max(i["width"] or 0 for i in infos) or 960),
                _even(max(i["height"] or 0 for i in infos) or 540))
    w, h = spec.split("x")
    return _even(w), _even(h)


def fit(iw, ih, tw, th):
    if not iw or not ih:
        return tw, th
    s = min(tw / iw, th / ih)
    return _even(iw * s), _even(ih * s)


def composite_slots(cams):
    """Camera names in the composite's tile order, row by row: a 2x2 grid of
    BMW_COMPOSE_LAYOUT when there are 3 or 4 cameras (a missing camera's tile
    is black), otherwise the cameras side by side."""
    rows = parse_layout()
    if len(cams) >= 3:
        return [c for row in rows for c in row]
    return [c for row in rows for c in row if c in cams]


COMPOSITE_COMMENT_RE = re.compile(rb"Dashcam USB composite;[ -~]*")


def read_composite_layout(path, max_moov=16 * 1024 * 1024):
    """The tile order build_command noted in a composite's comment metadata:
    camera names row by row, None for a black tile.  None if the file has no
    such note (or isn't readable)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            def read_at(off, n):
                f.seek(off)
                return f.read(n)
            for typ, off, bsize, hlen, flags in iter_boxes(read_at, 0, size):
                if typ != b"moov":
                    continue
                if flags & {"truncated", "corrupt"} or bsize > max_moov:
                    return None
                m = COMPOSITE_COMMENT_RE.search(read_at(off, bsize))
                if not m:
                    return None
                note = m.group().decode("ascii")
                fields = dict(part.strip().split("=", 1) for part in note.split(";") if "=" in part)
                slots = [c for c in fields.get("layout", "").split(",") if c]
                cams = set(c for c in fields.get("cameras", "").split(",") if c)
                if len(slots) not in (1, 2, 4):
                    return None
                return [c if c in cams else None for c in slots]
    except (OSError, ValueError, struct.error):
        return None
    return None


def build_command(clipset, infos, out_path, accel, live=False, burnin=None):
    """Return the ffmpeg argv for one ClipSet.  infos: camera -> ffprobe().

    live=True is for bmwlive.py: inputs are pipes fed while the car is still
    recording, so the length isn't known.  A missing camera's tile is then
    left to xstack's fill colour instead of a fixed-length black source, and
    there's no -t: the output ends when the inputs do.

    burnin: (ass_path, keys) to draw telemetry values over the composite
    (see bmwobd.burnin_ass); the keys are noted in the comment metadata."""
    cams = clipset.cameras
    slots = composite_slots(cams)
    tw, th = tile_size(list(infos.values()))
    first = infos[cams[0]]
    fps = float(env("BMW_COMPOSE_FPS", "0")) or round(first["fps"] or 30, 3)
    total = None if live else (max((infos[c]["duration"] or 0) + clipset.offset(c) for c in cams) or None)
    pix = "nv12" if accel.startswith("rkmpp") else "yuv420p"

    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", env("BMW_FFMPEG_LOGLEVEL", "error")]
    input_index = {}
    for cam in cams:
        if accel == "rkmpp":
            cmd += ["-hwaccel", "rkmpp", "-hwaccel_output_format", "drm_prime"]
        if live:
            cmd += ["-f", "mov"]        # pipe: can't be probed by extension
        cmd += ["-i", clipset.clips[cam].path]
        input_index[cam] = len(input_index)

    chains = []
    labels = []
    for n, cam in enumerate(slots):
        label = f"v{n}"
        labels.append(f"[{label}]")
        if cam not in cams:
            if live:
                labels.pop()
                continue
            chains.append(f"color=c=black:s={tw}x{th}:r={fps}"
                          + (f":d={total:.3f}" if total else "") + f",format={pix}[{label}]")
            continue
        info = infos[cam]
        fw, fh = fit(info["width"], info["height"], tw, th)
        steps = []
        if accel == "rkmpp":
            steps.append(f"scale_rkrga=w={fw}:h={fh}:format=nv12")
            steps.append("hwdownload")
            steps.append("format=nv12")
        else:
            steps.append(f"scale={fw}:{fh}")
        if (fw, fh) != (tw, th):
            steps.append(f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:color=black")
        steps.append("setsar=1")
        steps.append("setpts=PTS-STARTPTS")
        steps.append(f"fps={fps}")
        off = clipset.offset(cam)
        if off > 0:
            steps.append(f"tpad=start_duration={off:.3f}:color=black")
        steps.append(f"format={pix}")
        chains.append(f"[{input_index[cam]}:v]" + ",".join(steps) + f"[{label}]")

    if len(slots) == 4 and live and len(labels) == 3:
        # any three of the four 2x2 positions still span the full grid
        pos = ["0_0", "w0_0", "0_h0", "w0_h0"]
        layout = "|".join(pos[i] for i, c in enumerate(slots) if c in cams)
        chains.append("".join(labels) + f"xstack=inputs=3:layout={layout}:fill=black[vout]")
    elif len(slots) == 4:
        chains.append("".join(labels) + "xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[vout]")
    elif len(slots) == 2:
        chains.append("".join(labels) + "hstack=inputs=2[vout]")
    else:
        chains[-1] = chains[-1].rsplit("[", 1)[0] + "[vout]"

    vout = "[vout]"
    if burnin:
        chains.append(f"[vout]{burnin_filter(burnin[0], pix)}[vburn]")
        vout = "[vburn]"

    # Audio from the first camera that has it, delayed by the same amount as
    # that camera's video so the two stay in sync.
    maps = ["-map", vout]
    audio_cam = next((c for c in cams if infos[c]["has_audio"]), None)
    if audio_cam is not None and env("BMW_COMPOSE_AUDIO", "true") == "true":
        achain = f"[{input_index[audio_cam]}:a:0]asetpts=PTS-STARTPTS"
        off_ms = round(clipset.offset(audio_cam) * 1000)
        if off_ms > 0:
            achain += f",adelay=delays={off_ms}:all=1"
        chains.append(achain + "[aout]")
        maps += ["-map", "[aout]", "-c:a", "aac", "-b:a", "96k"]

    cmd += ["-filter_complex", ";".join(chains)] + maps

    cmd += encoder_args(accel, fps)
    if total:
        cmd += ["-t", f"{total:.3f}"]
    title = f"{clipset.stamp.replace('_', ' ', 1)} {clipset.event_type}"
    cmd += ["-tag:v", "hvc1", "-movflags", "+faststart",
            "-metadata", f"title={title}",
            "-metadata", f"comment=Dashcam USB composite; cameras={','.join(cams)}; layout={','.join(slots)}"
            + (f"; burnin={','.join(burnin[1])}" if burnin else ""),
            "-f", "mp4", out_path]
    return cmd


def encoder_args(accel, fps):
    """Video encoder options, plus BMW_COMPOSE_EXTRA_ARGS."""
    gop = str(max(1, round((fps or 30) * 2)))
    if accel.startswith("rkmpp"):
        args = ["-c:v", "hevc_rkmpp", "-b:v", env("BMW_COMPOSE_BITRATE", "8M"), "-g", gop]
    else:
        args = ["-c:v", "libx265", "-preset", env("BMW_COMPOSE_X265_PRESET", "ultrafast"),
                "-crf", env("BMW_COMPOSE_CRF", "26"), "-g", gop, "-x265-params", "log-level=error"]
    return args + shlex.split(env("BMW_COMPOSE_EXTRA_ARGS", ""))


def composite_size(clipset, infos):
    """(width, height) of the composite build_command makes."""
    tw, th = tile_size(list(infos.values()))
    n = len(clipset.cameras)
    return (tw * (2 if n >= 2 else 1), th * (2 if n >= 3 else 1))


# ---------------------------------------------------------------------------
# Telemetry (OBD-II data logged by bmwobd.py): sidecar files and burn-in
# ---------------------------------------------------------------------------

def burnin_filter(ass_path, pix):
    """Filters drawing an ASS file over the video. libass needs planar YUV,
    so nv12 from the hardware path is converted around it."""
    if not re.fullmatch(r"[\w./-]+", ass_path):
        raise ValueError(f"unsafe path for an ffmpeg filter: {ass_path!r}")
    return f"format=yuv420p,ass=filename={ass_path},format={pix}"


def telemetry_module():
    """bmwobd, or None if it isn't installed next to this script."""
    try:
        import bmwobd
        return bmwobd
    except ImportError:
        return None


def burnin_available():
    return "ass" in ffmpeg_caps()["filters"]


def composite_comment(path):
    """The comment bmwcam wrote into a composite ('' if none or unreadable)."""
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json",
                              "-show_entries", "format_tags=comment", path],
                             capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout or "{}").get("format", {}).get("tags", {}).get("comment", "") or ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def comment_burnin(comment):
    """The telemetry keys a composite's comment says were burned in."""
    m = re.search(r"burnin=([\w,]+)", comment or "")
    return m.group(1).split(",") if m else []


def telemetry_relpath(composite_rel):
    """The telemetry sidecar's path for a ..._Composite.mp4 path."""
    return composite_rel[:-len("_Composite.mp4")] + "_Telemetry.json"


def _mp4_duration(path):
    try:
        return inspect_mp4(path).get("duration_s")
    except (OSError, ValueError, struct.error):
        return None


def telemetry_sidecar(clipset, out_path, duration, tlog=None):
    """Write (if missing) and return the telemetry sidecar of a composite,
    or None when there's no telemetry. Never raises."""
    obd = telemetry_module()
    if obd is None:
        return None
    try:
        return obd.write_sidecars(out_path, clipset, duration, tlog=tlog)
    except Exception as e:      # telemetry must never stop a composite
        log(f"{clipset}: couldn't write the telemetry sidecar: {e}")
        return None


def prepare_burnin(clipset, out_path, duration, size, tlog=None):
    """(ass_path, keys) to burn telemetry into a composite of the given
    (width, height), or None if nothing is to be burned in."""
    obd = telemetry_module()
    if obd is None:
        return None
    ass = None
    try:
        settings = obd.load_settings()
        if not obd.burnin_keys(settings):
            return None
        if not burnin_available():
            log(f"{clipset}: telemetry burn-in is on, but this ffmpeg has no 'ass' filter "
                "(libass); the values are only in the sidecar file")
            return None
        sidecar = telemetry_sidecar(clipset, out_path, duration, tlog)
        if not sidecar:
            return None
        # a plain path needs no quoting in the filter graph
        fd, ass = tempfile.mkstemp(prefix="bmwburnin_", suffix=".ass")
        os.close(fd)
        keys = obd.burnin_ass(sidecar, ass, size[0], size[1], settings)
    except Exception as e:      # telemetry must never stop a composite
        log(f"{clipset}: couldn't prepare the telemetry burn-in: {e}")
        if ass:
            _unlink(ass)
        return None
    if not keys:
        _unlink(ass)
        return None
    return ass, keys


def build_burnin_command(src, out_path, ass, keys, accel, fps, comment=""):
    """ffmpeg argv re-encoding an existing composite with telemetry burned in."""
    pix = "nv12" if accel.startswith("rkmpp") else "yuv420p"
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", env("BMW_FFMPEG_LOGLEVEL", "error")]
    if accel == "rkmpp":
        cmd += ["-hwaccel", "rkmpp"]        # decoded frames come back to memory for libass
    cmd += ["-i", src, "-map", "0:v:0", "-map", "0:a?", "-vf", burnin_filter(ass, pix)]
    cmd += encoder_args(accel, fps or 30)
    comment = re.sub(r";? ?burnin=[\w,]*", "", comment or "").strip() or "Dashcam USB composite"
    cmd += ["-c:a", "copy", "-map_metadata", "0", "-tag:v", "hvc1", "-movflags", "+faststart",
            "-metadata", f"comment={comment}; burnin={','.join(keys)}", "-f", "mp4", out_path]
    return cmd


def burnin_composite(clipset, path, accel=None, tlog=None):
    """Burn telemetry into an existing composite that hasn't got it (made
    before burn-in was turned on, or before the telemetry was there),
    replacing it. Returns True if it was done."""
    obd = telemetry_module()
    try:
        if obd is None or not obd.burnin_keys():
            return False
    except Exception:
        return False
    comment = composite_comment(path)
    if comment_burnin(comment):
        return False
    info = ffprobe(path)
    if not info["width"]:
        return False
    burn = prepare_burnin(clipset, path, info["duration"], (info["width"], info["height"]), tlog)
    if not burn:
        return False
    try:
        accel = choose_accel(accel)
    except RuntimeError as e:
        _unlink(burn[0])
        log(f"{clipset}: can't burn in telemetry: {e}")
        return False
    tmp = path + ".burnin.partial"
    cmd = build_burnin_command(path, tmp, burn[0], burn[1], accel, info["fps"], comment)
    log(f"{clipset}: burning {', '.join(burn[1])} into the composite ({accel})")
    detail(f"  ffmpeg command: {shlex.join(cmd)}")
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(300.0, 10 * (info["duration"] or 0)))
        ok = proc.returncode == 0 and clip_complete(tmp)
        err = proc.stderr.strip()[-1000:]
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, err = False, str(e)
    finally:
        _unlink(burn[0])
    if not ok:
        _unlink(tmp)
        log(f"{clipset}: telemetry burn-in failed ({err or 'no output'}); keeping the composite without it")
        return False
    os.replace(tmp, path)
    detail(f"  burn-in took {time.monotonic() - t0:.1f}s")
    return True


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def compose_timeout(clipset, infos):
    """Seconds to allow ffmpeg for one set: BMW_COMPOSE_TIMEOUT, or 10x the
    video length (software encoding can be far slower than realtime), with a
    5 minute floor."""
    fixed = float(env("BMW_COMPOSE_TIMEOUT", "0"))
    if fixed > 0:
        return fixed
    total = max((infos[c]["duration"] or 0) + clipset.offset(c) for c in clipset.cameras)
    return max(300.0, 10 * total)


def compose_set(clipset, out_path, accel=None, dry_run=False):
    """Compose one ClipSet into out_path.  Returns a stats dict."""
    accel = choose_accel(accel)
    infos = {c: ffprobe(clipset.clips[c].path) for c in clipset.cameras}
    for c in clipset.cameras:
        detail(f"  {clipset.stamp} {c}: {describe_info(infos[c])}, starts +{clipset.offset(c):.0f}s, "
               f"{file_mb(clipset.clips[c].path)} ({clipset.clips[c].rel or clipset.clips[c].path})")
    bad = [c for c, i in infos.items() if not i["width"]]
    if bad:
        raise RuntimeError(f"unreadable input(s) for {clipset}: {', '.join(bad)} "
                           "(incomplete recording? see 'bmwcam.py inspect')")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".partial"
    total = max((infos[c]["duration"] or 0) + clipset.offset(c) for c in clipset.cameras)
    burn = None
    if not dry_run:
        telemetry_sidecar(clipset, out_path, total)
        burn = prepare_burnin(clipset, out_path, total, composite_size(clipset, infos))
    cmd = build_command(clipset, infos, tmp, accel, burnin=burn)
    stats = {"set": repr(clipset), "accel": accel, "cameras": clipset.cameras,
             "inputs": {c: infos[c] for c in clipset.cameras}, "command": cmd}
    if dry_run:
        print(shlex.join(cmd))
        return stats
    timeout = compose_timeout(clipset, infos)
    log(f"composing {clipset} -> {out_path} ({accel}, timeout {timeout:.0f}s)")
    detail(f"  ffmpeg command: {shlex.join(cmd)}")
    t0 = time.monotonic()
    try:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        finally:
            if burn:
                _unlink(burn[0])
    except subprocess.TimeoutExpired as e:
        # subprocess.run has already killed ffmpeg
        _unlink(tmp)
        err = (e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or ""))
        detail(f"  ffmpeg output before the timeout: {err.strip()[-1000:] or '(none)'}")
        raise RuntimeError(f"ffmpeg timed out after {timeout:.0f}s for {clipset} "
                           "(hung hardware encoder?)")
    elapsed = time.monotonic() - t0
    if proc.returncode != 0:
        _unlink(tmp)
        detail(f"  ffmpeg exited {proc.returncode} after {elapsed:.1f}s")
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}) for {clipset}: {proc.stderr.strip()[-2000:]}")
    os.replace(tmp, out_path)
    out_info = ffprobe(out_path)
    duration = out_info["duration"] or 0
    stats.update(elapsed_s=round(elapsed, 2), duration_s=duration,
                 speed=round(duration / elapsed, 2) if elapsed else None,
                 out_size=os.path.getsize(out_path), output=out_info)
    log(f"composed {clipset}: {duration:.1f}s of video in {elapsed:.1f}s "
        f"({stats['speed']}x realtime), {stats['out_size'] / 1e6:.1f} MB")
    detail(f"  output {describe_info(out_info)} -> {out_path}")
    if proc.stderr.strip():
        detail(f"  ffmpeg warnings: {proc.stderr.strip()[-1000:]}")
    return stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_scan(args):
    sets = group_clips(find_clips(args.paths))
    if args.json:
        print(json.dumps([{"stamp": s.stamp, "type": s.event_type, "cameras": s.cameras,
                           "offsets": {c: s.offset(c) for c in s.cameras},
                           "files": {c: s.clips[c].path for c in s.cameras}} for s in sets], indent=1))
        return 0
    types = {}
    for s in sets:
        types[s.event_type] = types.get(s.event_type, 0) + 1
        offs = ", ".join(f"{c}+{s.offset(c):.0f}s" for c in s.cameras if s.offset(c))
        print(f"{s.stamp}  {s.event_type:<12} {'+'.join(s.cameras):<24} {offs}")
    print(f"{len(sets)} clip set(s); event types: "
          + (", ".join(f"{t}={n}" for t, n in sorted(types.items())) or "none"), file=sys.stderr)
    return 0


def cmd_inspect(args):
    for p in args.files:
        r = inspect_mp4(p)
        if not args.verbose:
            r.pop("boxes")
        print(json.dumps({"file": p, **r}, indent=None if args.compact else 1))
    return 0


def cmd_compose(args):
    sets = group_clips(find_clips(args.paths))
    if not sets:
        log("no BMW clips found")
        return 1
    failures = 0
    all_stats = []
    for s in sets:
        out = os.path.join(args.output, s.output_relpath() if args.tree else os.path.basename(s.output_relpath()))
        if os.path.exists(out) and not args.force:
            log(f"skipping {s}: {out} exists")
            continue
        try:
            all_stats.append(compose_set(s, out, args.accel, args.dry_run))
        except RuntimeError as e:
            log(str(e))
            failures += 1
    if args.stats_json:
        with open(args.stats_json, "w") as f:
            json.dump(all_stats, f, indent=1)
    return 1 if failures else 0


SHORT_BYTES = 100000                # archiveloop skips files smaller than this


def validate_settings():
    """Raise ValueError naming the first malformed BMW_* setting."""
    parse_layout()
    try:
        if env("BMW_COMPOSE_TILE", "960x540").lower() != "native":
            tile_size([])
    except ValueError:
        raise ValueError(f"BMW_COMPOSE_TILE must be WxH or native: {env('BMW_COMPOSE_TILE')!r}")
    for name, default in (("BMW_GROUP_TOLERANCE", "2"), ("BMW_COMPOSE_FPS", "0"),
                          ("BMW_COMPOSE_TIMEOUT", "0"), ("BMW_COMPOSE_MAX_SECONDS", "1800"),
                          ("BMW_COMPOSE_MAX_FAILURES", "3"), ("BMW_INCOMPLETE_RUNS", "2"),
                          ("BMW_LIVE_WAIT", "300")):
        try:
            float(env(name, default))
        except ValueError:
            raise ValueError(f"{name} must be a number: {env(name)!r}")
    try:
        shlex.split(env("BMW_COMPOSE_EXTRA_ARGS", ""))
    except ValueError as e:
        raise ValueError(f"BMW_COMPOSE_EXTRA_ARGS: {e}")


def _env_number(name, default, cast=float):
    try:
        return cast(float(env(name, str(default))))
    except ValueError:
        return cast(default)


def clip_complete(path):
    """True if path is a finished MP4.

    Plain MP4: the index (moov) is present and no box is open or cut short.
    Fragmented MP4, as the BMW Drive Recorder writes: additionally the mfra
    box the car writes when it closes the file, since a snapshot taken
    between two fragments otherwise looks complete."""
    try:
        r = inspect_mp4(path)
    except Exception:
        return False
    return bool(r["complete"] and (r.get("mfra") or not r["fragmented"]))


def clip_readable(path):
    """True if ffprobe finds a video stream in path (for a cut-off clip:
    enough of it is left to compose)."""
    try:
        return bool(ffprobe(path)["width"])
    except Exception:
        return False


def load_state(path):
    state = {}
    if path:
        try:
            with open(path) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
    if not isinstance(state, dict):
        state = {}
    for key in ("incomplete", "failures"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def save_state(path, state):
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def cmd_compose_list(args):
    """archiveloop entry point.

    Reads the archive candidate list (paths relative to --root) and writes:
      --defer    : BMW clips to hold back from this upload. A clip is held
                   back while it isn't a finished MP4 (the car may still be
                   writing it), until it has looked the same for
                   BMW_INCOMPLETE_RUNS runs; when composing, the rest of its
                   clip set is held back with it, so the set is composed
                   once, complete.
      --out-list : every finished composite under --out-root (relative) that
                   isn't in --uploaded yet, so leftovers from an interrupted
                   earlier run are uploaded too
      --map      : "<composite>\t<source>" for each candidate in a composite

    With --composites-only (BMW_ARCHIVE_RAW=false) archiveloop uploads only
    the raw clips that aren't in --map. So a set that isn't composed for a
    passing reason (the time budget ran out, bmwlive.py is still on it, or
    composing failed but will be retried) has its raw clips added to
    --defer for the next run. Raw clips are only let through when the set
    can't be composed at all: no encoder, composing disabled, or given up
    after BMW_COMPOSE_MAX_FAILURES. A clip cut off by a power loss is then
    composed with the rest of its set when ffprobe can still read it.

    Clip sets are completed with the other cameras' files in the same folder
    under --root, even ones archived earlier, so a run that only sees some of
    a recording's cameras doesn't produce (and upload) a partial composite.
    Recordings bmwlive.py is composing are waited for (BMW_LIVE_WAIT) rather
    than encoded twice. --state keeps the incomplete-file and failure
    counters between runs.

    Composites stay in --out-root after upload (archiveloop uploads a hard
    link and records the upload in --uploaded), so they can be watched on
    the device; manage_free_space.sh deletes them when space runs low.
    """
    budget = float(args.max_seconds if args.max_seconds is not None
                   else _env_number("BMW_COMPOSE_MAX_SECONDS", 1800))
    t_start = time.monotonic()
    state = load_state(args.state)

    accel = None
    if not args.no_compose:
        try:
            validate_settings()
            accel = choose_accel(args.accel)
        except (ValueError, RuntimeError) as e:
            log(f"{e}; skipping composites")
            accel = None
        if accel == "software" and env("BMW_COMPOSE_ALLOW_SOFTWARE", "false") != "true":
            log("no hardware HEVC encoder (hevc_rkmpp) found; skipping composites. "
                "Set BMW_COMPOSE_ALLOW_SOFTWARE=true to use libx265 (slow).")
            accel = None
    composing = accel is not None
    composites_only = args.composites_only
    detail(f"compose-list: encoder {accel or 'none'}"
           + (" (composing disabled: BMW_COMPOSE=false or ARCHIVE_SYSTEM=none)" if args.no_compose else "")
           + f", raw clips {'held for composites (BMW_ARCHIVE_RAW=false)' if composites_only else 'uploaded too'}"
           + f", time budget {f'{budget:.0f}s' if budget else 'none'}"
           + f", max failures {_env_number('BMW_COMPOSE_MAX_FAILURES', 3, int)}"
           + f", live wait {_env_number('BMW_LIVE_WAIT', 300):.0f}s")
    if composites_only and not composing:
        log("BMW_ARCHIVE_RAW=false, but no composites can be built now; raw clips of sets "
            "without a composite are uploaded instead")

    candidates = {}                 # rel -> Clip
    with open(args.list) as f:
        for line in f:
            rel = line.rstrip("\n")
            c = parse_clip(rel, rel=rel)
            if c:
                c.path = os.path.join(args.root, rel)
                candidates[rel] = c
    by_type = {}
    for c in candidates.values():
        by_type[c.event_type] = by_type.get(c.event_type, 0) + 1
    detail(f"{len(candidates)} BMW candidate file(s) in the archive list"
           + (": " + ", ".join(f"{t} {n}" for t, n in sorted(by_type.items())) if by_type else ""))

    # 1. Hold back clips the car may still be writing. A file that stays
    #    unfinished at the same size across runs was cut off (power loss)
    #    and is let through to be uploaded as it is.
    wait_runs = _env_number("BMW_INCOMPLETE_RUNS", 2, int)
    waiting, abandoned, incomplete = set(), set(), {}
    for rel, c in sorted(candidates.items()):
        if clip_complete(c.path):
            continue
        try:
            size = os.path.getsize(c.path)
        except OSError:
            size = -1
        prev = state["incomplete"].get(rel)
        seen = prev.get("seen", 0) + 1 if isinstance(prev, dict) and prev.get("size") == size else 1
        incomplete[rel] = {"size": size, "seen": seen}
        if seen >= wait_runs:
            if composites_only and composing and clip_readable(c.path):
                # raw clips aren't uploaded: compose what was recorded
                log(f"{rel} is still unfinished at {size} bytes after {seen} run(s); "
                    "composing it as it is")
                continue
            abandoned.add(rel)
            log(f"{rel} is still unfinished at {size} bytes after {seen} run(s); uploading it as is")
        else:
            waiting.add(rel)
            log(f"{rel} is unfinished (still being recorded?); holding it back")
    state["incomplete"] = incomplete
    usable = {rel: c for rel, c in candidates.items() if rel not in waiting and rel not in abandoned}

    # 2. Group, completing each set with the other cameras' files from the
    #    same folder (finished, not short, not already a candidate).
    pool = list(usable.values()) + [candidates[r] for r in waiting]
    for d in sorted({os.path.dirname(rel) for rel in usable}):
        try:
            names = sorted(os.listdir(os.path.join(args.root, d)))
        except OSError:
            continue
        for name in names:
            rel = os.path.join(d, name)
            if rel in candidates:
                continue
            c = parse_clip(rel, rel=rel)
            if not c:
                continue
            c.path = os.path.join(args.root, rel)
            try:
                if os.path.getsize(c.path) < SHORT_BYTES:
                    continue
            except OSError:
                continue
            if clip_complete(c.path):
                pool.append(c)
    sets = group_clips(pool, _env_number("BMW_GROUP_TOLERANCE", 2))
    for s in sets:
        new = [c for c in s.clips.values() if c.rel in candidates]
        if not new:
            continue
        extra = len(s.clips) - len(new)
        detail(f"{s}: {len(new)} new file(s)"
               + (f", {extra} from earlier runs" if extra else "")
               + (", waiting for an unfinished camera" if any(c.rel in waiting for c in new) else ""))

    defer = set(waiting)
    to_compose = []
    for s in sets:
        members = [c.rel for c in s.clips.values()]
        if any(r in waiting for r in members):
            out = os.path.join(args.out_root, s.output_relpath())
            if os.path.exists(out) and not live_busy(args.live_root, s) and clip_complete(out):
                # bmwlive.py finished this recording after the car stopped
                # writing to it (switched off mid-recording, so no mfra):
                # it's as finished as it will get
                for r in members:
                    if r in waiting:
                        log(f"{r} has no end marker but was composed live; archiving it")
                        waiting.discard(r)
                        defer.discard(r)
                        state["incomplete"].pop(r, None)
                        usable[r] = candidates[r]
                to_compose.append(s)
                continue
            if composing:
                held = sorted(r for r in members if r in candidates)
                defer.update(held)
                detail(f"{s}: holding back {len(held)} file(s) with it until the unfinished camera is done")
            continue
        if any(r in usable for r in members):
            to_compose.append(s)
    log(f"{len(candidates)} BMW file(s) to archive, {len(to_compose)} clip set(s) to compose, "
        f"{len(defer)} file(s) held back")

    # 3. Compose, or pick up what bmwlive.py or an earlier run composed. A
    #    set that keeps failing is given up on after BMW_COMPOSE_MAX_FAILURES
    #    runs (its raw clips are still archived).
    max_fail = _env_number("BMW_COMPOSE_MAX_FAILURES", 3, int)
    live_wait = _env_number("BMW_LIVE_WAIT", 300)
    uploaded_before = read_uploaded(args.uploaded) if args.uploaded else set()
    obd = telemetry_module()
    tlog = obd.TelemetryLog() if obd else None
    current = {s.output_relpath() for s in sets}
    failures = {k: v for k, v in state["failures"].items() if k in current and isinstance(v, int)}
    mapping = []

    def hold(clipset, why):
        """With --composites-only, keep a set's raw clips for the next run."""
        members = sorted(c.rel for c in clipset.clips.values() if c.rel in usable)
        if composites_only and members:
            log(f"{clipset} {why}; holding back its {len(members)} raw clip(s) until it's composed")
            defer.update(members)

    out_of_time = False
    for s in to_compose:
        rel_out = s.output_relpath()
        out = os.path.join(args.out_root, rel_out)
        if budget and time.monotonic() - t_start > budget and not (
                os.path.exists(out) and clip_complete(out)):
            # sets that are already composed are still mapped below
            if not out_of_time:
                log(f"compose time budget of {budget:.0f}s used up; remaining sets wait for next archive run")
                out_of_time = True
            hold(s, "waits for the next archive run")
            continue
        busy = live_busy(args.live_root, s)
        if busy and not os.path.exists(out):
            # bmwlive.py is composing this one (usually only its last
            # seconds are left): wait for it rather than encode it twice
            log(f"{s} is being composed live, waiting up to {live_wait:.0f}s")
            wait_start = time.monotonic()
            deadline = wait_start + live_wait
            while busy and not os.path.exists(out) and time.monotonic() < deadline:
                if budget and time.monotonic() - t_start > budget:
                    break
                time.sleep(5)
                busy = live_busy(args.live_root, s)
            waited = time.monotonic() - wait_start
            if os.path.exists(out):
                log(f"{s}: live composite arrived after waiting {waited:.0f}s")
            else:
                log(f"{s}: bmwlive.py {'is still busy' if busy else 'stopped without a composite'} "
                    f"after waiting {waited:.0f}s")
        nfail = failures.get(rel_out, 0)
        try:
            if os.path.exists(out) and clip_complete(out):
                log(f"{rel_out} already composed")
                detail(f"{s}: using the existing composite ({file_mb(out)}, written "
                       f"{datetime.datetime.fromtimestamp(os.path.getmtime(out)):%Y-%m-%d %H:%M:%S})")
                if composing and rel_out not in uploaded_before:
                    # composed live, or before burn-in was turned on
                    burnin_composite(s, out, accel, tlog)
            elif busy:
                log(f"{s} is still being composed live; it goes with the next archive run")
                hold(s, "is still being composed live")
                continue
            elif not composing:
                detail(f"{s}: no composite and composing isn't possible this run; "
                       + ("raw clips are uploaded" if not composites_only else "raw clips go up instead"))
                continue
            elif max_fail > 0 and nfail >= max_fail:
                log(f"skipping {s}: failed {nfail} time(s) before"
                    + ("; uploading its raw clips instead" if composites_only else ""))
                continue
            else:
                log(f"{s}: no live composite ({live_state(args.live_root, s)}); "
                    f"composing it at archive time"
                    + (f" (attempt {nfail + 1}" + (f" of {max_fail})" if max_fail > 0 else ")") if nfail else ""))
                compose_set(s, out, accel)
                try:
                    write_sources(args.out_root, rel_out,
                                  {c.camera: (os.path.basename(c.path), os.path.getsize(c.path))
                                   for c in s.clips.values()})
                except OSError as e:
                    log(f"couldn't record the sources of {rel_out}: {e}")
                if budget:
                    detail(f"compose time budget: {max(0, budget - (time.monotonic() - t_start)):.0f}s left")
            mapping += [(rel_out, c.rel) for c in s.clips.values() if c.rel in usable]
            failures.pop(rel_out, None)
        except Exception as e:  # one bad set must not stop the others
            failures[rel_out] = nfail + 1
            log(f"{e} (failure {nfail + 1}" + (f" of {max_fail})" if max_fail > 0 else ")"))
            if max_fail <= 0 or nfail + 1 < max_fail:
                hold(s, "will be composed again on the next run")
            elif composites_only:
                log(f"giving up on composing {s}; uploading its raw clips instead")
    state["failures"] = failures

    # Telemetry sidecars, also for recordings that have no composite (yet)
    if tlog is not None and tlog.files:
        for s in to_compose:
            out = os.path.join(args.out_root, s.output_relpath())
            duration = max((_mp4_duration(c.path) or 0) + s.offset(c.camera)
                           for c in s.clips.values())
            telemetry_sidecar(s, out, duration, tlog)

    with open(args.map, "w") as f:
        for out, src in mapping:
            f.write(f"{out}\t{src}\n")
    if args.defer:
        with open(args.defer, "w") as f:
            for rel in sorted(defer):
                f.write(rel + "\n")
    finished = []
    if os.path.isdir(args.out_root):
        for dirpath, _, filenames in os.walk(args.out_root):
            for name in filenames:
                if name.endswith((".mp4", "_Telemetry.json", ".srt")):
                    finished.append(os.path.relpath(os.path.join(dirpath, name), args.out_root))
                elif name.endswith(".partial"):
                    _unlink(os.path.join(dirpath, name))
    uploaded = read_uploaded(args.uploaded) if args.uploaded else set()
    if args.uploaded and os.path.isdir(os.path.dirname(os.path.abspath(args.uploaded))):
        # forget composites that have since been deleted
        write_uploaded(args.uploaded, uploaded & set(finished))
    pending = sorted(set(finished) - uploaded)
    with open(args.out_list, "w") as f:
        for rel in pending:
            f.write(rel + "\n")
    try:
        save_state(args.state, state)
    except OSError as e:
        log(f"couldn't save state to {args.state}: {e}")
    extra = sum(1 for rel in pending if not rel.endswith(".mp4"))
    log(f"{len(pending) - extra} composite(s) ready to upload"
        + (f" (plus {extra} telemetry file(s))" if extra else "")
        + f", {len(finished) - len(pending)} file(s) already uploaded")
    pending_bytes = 0
    for rel in pending:
        try:
            pending_bytes += os.path.getsize(os.path.join(args.out_root, rel))
        except OSError:
            pass
        detail(f"  to upload: {rel} ({file_mb(os.path.join(args.out_root, rel))})")
    covered = {src for _, src in mapping}
    raw_up = sorted(r for r in candidates if r not in covered and r not in defer)
    detail(f"compose-list finished in {time.monotonic() - t_start:.0f}s: "
           f"{len(covered)} raw file(s) covered by a composite, {len(defer)} held back, "
           f"{len(raw_up)} raw BMW file(s) left in the upload list"
           + (" (BMW_ARCHIVE_RAW=true)" if not composites_only else "")
           + f", {len(pending) - extra} composite(s)"
           + (f" and {extra} telemetry file(s)" if extra else "")
           + f" to upload ({mb(pending_bytes)})")
    if composites_only:
        for r in raw_up:
            reason = ("cut off and unreadable" if r in abandoned
                      else "its set couldn't be composed")
            detail(f"  raw upload: {r} ({reason})")
    for r in sorted(defer):
        detail(f"  held back: {r}")
    return 0


SOURCES_DIR = ".sources"


def sources_path(composed_root, rel_out):
    """Where the record of a composite's raw sources is kept: under
    <composed_root>/.sources/, so it isn't listed next to the composites."""
    return os.path.join(composed_root, SOURCES_DIR, rel_out + ".json")


def write_sources(composed_root, rel_out, files):
    """Record which raw file of each camera went into a composite, and how
    many of its bytes: files is camera -> (raw file name, bytes used).
    prune-raw only deletes a raw file that is no bigger than that."""
    path = sources_path(composed_root, rel_out)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump({"cameras": {cam: {"name": name, "bytes": int(nbytes)}
                               for cam, (name, nbytes) in sorted(files.items())}}, f, indent=1)
    os.replace(tmp, path)


def read_sources(composed_root, rel_out):
    """camera -> {"name", "bytes"} recorded by write_sources, or None."""
    try:
        with open(sources_path(composed_root, rel_out)) as f:
            cams = json.load(f).get("cameras")
    except (OSError, ValueError, AttributeError):
        return None
    return cams if isinstance(cams, dict) else None


def cmd_prune_raw(args):
    """Delete raw clips from the car's drive once their composite is done
    (BMW_DELETE_RAW=true).

    archiveloop runs this while the drive is mounted and taken away from the
    car (the car caches the FAT, so files can't be deleted under it), so it
    has to be quick: it only compares file sizes. Whatever built a composite
    (bmwlive.py, or compose-list at archive time) recorded each camera's raw
    file and how many of its bytes went in (see write_sources). A raw file
    is deleted when the composite is finished, bmwlive.py isn't working on
    it, and the file is no bigger than what went in. So a camera that was
    cut short in the composite (an I/O error while the car was recording,
    say) keeps its raw file, and a composite without that record keeps all
    of its set's raw files.
    """
    clips = find_clips([args.root])
    sets = group_clips(clips, _env_number("BMW_GROUP_TOLERANCE", 2))
    deleted = kept = 0
    freed = 0
    for s in sets:
        rel_out = s.output_relpath()
        out = os.path.join(args.composed_root, rel_out)
        why = None
        sources = None
        if not os.path.exists(out):
            why = "no composite"
        elif live_busy(args.live_root, s):
            why = "bmwlive.py is still composing it"
        elif not clip_complete(out):
            why = "composite isn't finished"
        else:
            sources = read_sources(args.composed_root, rel_out)
            if sources is None:
                why = "no record of what went into the composite (made before BMW_DELETE_RAW checked sizes)"
        if why:
            kept += len(s.cameras)
            (detail if why == "no composite" else log)(f"keeping raw clips of {s}: {why}")
            continue
        for cam in s.cameras:
            path = s.clips[cam].path
            name = os.path.basename(path)
            src = sources.get(cam)
            try:
                size = os.path.getsize(path)
            except OSError as e:
                log(f"couldn't read {path}: {e}")
                kept += 1
                continue
            if not isinstance(src, dict) or src.get("name") != name:
                log(f"keeping {name}: the composite wasn't made from it")
                kept += 1
                continue
            used = src.get("bytes") or 0
            if size > used:
                log(f"keeping {name}: the composite has only {mb(used)} of its {mb(size)}")
                kept += 1
                continue
            try:
                if not args.dry_run:
                    os.unlink(path)
            except OSError as e:
                log(f"couldn't delete {path}: {e}")
                kept += 1
                continue
            deleted += 1
            freed += size
            detail(f"{'would delete' if args.dry_run else 'deleted'} {os.path.relpath(path, args.root)}")
    log(f"{'would delete' if args.dry_run else 'deleted'} {deleted} raw clip file(s) "
        f"({mb(freed)}) whose composite is done; kept {kept}")
    return 0


def bmwlive_running():
    """True if a 'bmwlive.py run' process exists (without touching its lock,
    which would make a starting bmwlive.py think another one is running)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"bmwlive.py") for a in argv) and b"run" in argv:
            return True
    return False


def live_state(live_root, clipset):
    """Why there's no live composite for clipset, for the log."""
    if env("BMW_LIVE", "true") != "true":
        return "live composing is off (BMW_LIVE=false)"
    if not live_root or not os.path.isdir(live_root):
        return "bmwlive.py hasn't run on this board"
    key = f"{clipset.stamp}_{clipset.event_type}"
    try:
        with open(os.path.join(live_root, ".failed")) as f:
            if key in {line.strip() for line in f}:
                return "the live compose failed; see the bmwlive lines above"
    except OSError:
        pass
    running = bmwlive_running()
    if os.path.isdir(os.path.join(live_root, key)):
        return ("bmwlive.py has started it but not finished" if running
                else "bmwlive.py stopped while composing it")
    if not running:
        return "bmwlive.py isn't running (no hardware encoder, or it stopped)"
    return "bmwlive.py didn't see it being recorded (board off, or recorded before bmwlive.py started)"


def live_busy(live_root, clipset):
    """True while bmwlive.py holds the lock of this recording."""
    if not live_root:
        return False
    lock = os.path.join(live_root, f"{clipset.stamp}_{clipset.event_type}", "lock")
    if not os.path.exists(lock):
        return False
    try:
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
    except OSError:
        return True


def read_uploaded(path):
    try:
        with open(path) as f:
            return {line.rstrip("\n") for line in f if line.strip()}
    except OSError:
        return set()


def write_uploaded(path, names):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        for rel in sorted(names):
            f.write(rel + "\n")
    os.replace(tmp, path)


def _cached_durations(cache_path):
    try:
        with open(cache_path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


SNAPSHOT_LINK_RE = re.compile(r"^(?P<dir>.*/snapshots/snap-\d+)/mnt/")


def _clip_link_target(path):
    """Where a BMWClips link points, or None if it isn't a symlink."""
    try:
        return os.readlink(path)
    except OSError:
        return None


def _clip_exists(path):
    """True if the clip a BMWClips entry stands for still exists.

    Links into a snapshot are checked against the snapshot's image
    (<snapshots>/snap-N/snap.bin) rather than by following them: following
    one goes through the autofs mount point, which loop-mounts the snapshot.
    """
    target = _clip_link_target(path)
    m = SNAPSHOT_LINK_RE.match(target) if target else None
    if m:
        return os.path.exists(os.path.join(m["dir"], "snap.bin"))
    return os.path.exists(path)


def _weblist_signature(args):
    """A cheap fingerprint of everything the weblist output depends on.

    Adding, replacing or removing a clip link or a composite changes the
    mtime of the directory holding it; releasing a snapshot changes the
    snapshots directory. Nothing is followed into a snapshot here.
    """
    parts = []

    def tree(top):
        for dirpath, dirnames, _ in os.walk(top):
            dirnames.sort()
            try:
                parts.append(f"{dirpath}:{os.stat(dirpath).st_mtime_ns}")
            except OSError:
                pass

    tree(os.path.join(args.root, "BMWClips"))
    tree(args.composed_root)
    for p in (os.path.join(args.composed_root, ".uploaded"), args.snapshots):
        try:
            st = os.stat(p)
            parts.append(f"{p}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{p}:-")
    return "\n".join(parts)


def _read_listing(path):
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("listing"), dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def cmd_weblist(args):
    """Print the recordings under <root>/BMWClips as JSON, for the web viewer.

    Each recording lists its camera files (relative to --root), each
    camera's start offset, the recording's duration (read from the MP4
    header, no ffprobe) and its composite if one is in --composed-root.
    Composites whose raw clips are gone are listed too, with no cameras.

    The web UI runs this on every page load and refresh, so it must be
    cheap and must not pile up: only one run builds the list at a time
    (others wait on a lock and then use its result), and the whole result
    is kept until a clip link, composite or snapshot is added or removed.
    Durations are cached by file identity because snapshot and composite
    files never change.
    """
    if not args.cache:
        listing = _weblist_build(args)
    else:
        listing = _weblist_cached(args)
    json.dump(listing, sys.stdout, indent=None if args.compact else 1)
    print()
    return 0


def _weblist_cached(args):
    out_cache = args.cache + ".list"
    lock_path = args.cache + ".lock"
    sig = _weblist_signature(args)
    cached = _read_listing(out_cache)
    if cached and cached.get("signature") == sig:
        return cached["listing"]

    try:
        lock = open(lock_path, "a")
    except OSError:
        return _weblist_build(args)
    with lock:
        deadline = time.monotonic() + args.lock_wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    # Another run is still busy: answer with what we have
                    # rather than starting a second full scan.
                    if cached:
                        return cached["listing"]
                    return {"recordings": []}
                time.sleep(0.2)
        # The run we waited for has most likely just written the result.
        sig = _weblist_signature(args)
        cached = _read_listing(out_cache)
        if cached and cached.get("signature") == sig:
            return cached["listing"]
        listing = _weblist_build(args)
        try:
            tmp = out_cache + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"signature": sig, "listing": listing}, f)
            os.replace(tmp, out_cache)
        except OSError:
            pass
        return listing


def _weblist_build(args):
    base = os.path.join(args.root, "BMWClips")
    clips = []
    if os.path.isdir(base):
        # BMWClips/<type>/<date>/ are real directories holding links to the
        # files, so there is no need to follow links while walking.
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames.sort()
            for name in sorted(filenames):
                c = parse_clip(os.path.join(dirpath, name))
                if c and _clip_exists(c.path):     # skip links into released snapshots
                    c.rel = os.path.relpath(c.path, args.root)
                    clips.append(c)

    cache = _cached_durations(args.cache) if args.cache else {}
    new_cache = {}

    def identity(path):
        # A file in a snapshot never changes, so its link target is enough to
        # identify it and a cached value needs no stat (which would mount
        # the snapshot).
        target = _clip_link_target(path)
        if target and SNAPSHOT_LINK_RE.match(target):
            return "snap:" + target
        try:
            st = os.stat(path)
        except OSError:
            return None
        return f"{os.path.realpath(path)}:{st.st_size}:{int(st.st_mtime)}"

    def duration(path):
        key = identity(path)
        if key is None:
            return None
        if key in cache:
            d = cache[key]
        else:
            try:
                r = inspect_mp4(path)
                d = r.get("duration_s") if r["complete"] else None
            except (OSError, ValueError, struct.error):
                d = None
        new_cache[key] = d
        return d

    def layout(path, cameras):
        """Tile order of a composite, for zooming to one camera in the
        viewer: read from the file, else worked out from the cameras."""
        key = identity(path)
        slots = None
        if key is not None:
            key = "layout:" + key
            slots = cache[key] if key in cache else read_composite_layout(path)
            new_cache[key] = slots
        if slots is None and cameras:
            try:
                slots = [c if c in cameras else None for c in composite_slots(cameras)]
            except ValueError:
                slots = None
        return slots

    uploaded = read_uploaded(os.path.join(args.composed_root, ".uploaded"))
    recordings = []
    for s in group_clips(clips):
        total = None
        durations = {}
        for cam in s.cameras:
            d = duration(s.clips[cam].path)
            durations[cam] = d
            if d:
                total = max(total or 0, s.offset(cam) + d)
        composite = s.output_relpath()
        have_composite = os.path.isfile(os.path.join(args.composed_root, composite))
        telemetry = telemetry_relpath(composite)
        recordings.append({
            "stamp": s.stamp,
            "type": s.event_type,
            "cameras": s.cameras,
            "files": {cam: s.clips[cam].rel for cam in s.cameras},
            "offsets": {cam: s.offset(cam) for cam in s.cameras},
            "durations": durations,
            "duration": round(total, 3) if total else None,
            "composite": composite if have_composite else None,
            "composite_layout": (layout(os.path.join(args.composed_root, composite), s.cameras)
                                 if have_composite else None),
            "composite_uploaded": have_composite and composite in uploaded,
            "telemetry": telemetry if os.path.isfile(os.path.join(args.composed_root, telemetry)) else None,
        })

    # composites kept after their raw footage was deleted
    listed = {r["composite"] for r in recordings if r["composite"]}
    orphans = []
    if os.path.isdir(args.composed_root):
        for dirpath, _, filenames in os.walk(args.composed_root):
            for name in filenames:
                m = COMPOSITE_RE.match(name)
                rel = os.path.relpath(os.path.join(dirpath, name), args.composed_root)
                if m and rel not in listed:
                    orphans.append({
                        "stamp": m["date"] + "_" + m["time"],
                        "type": m["type"],
                        "cameras": [],
                        "files": {},
                        "offsets": {},
                        "durations": {},
                        "duration": duration(os.path.join(dirpath, name)),
                        "composite": rel,
                        "composite_layout": layout(os.path.join(dirpath, name), []),
                        "composite_uploaded": rel in uploaded,
                        "telemetry": (telemetry_relpath(rel) if os.path.isfile(
                            os.path.join(args.composed_root, telemetry_relpath(rel))) else None),
                                })
    recordings = sorted(recordings + orphans, key=lambda r: (r["stamp"], r["type"]))

    if args.cache and new_cache != cache:
        try:
            tmp = args.cache + ".tmp"
            with open(tmp, "w") as f:
                json.dump(new_cache, f)
            os.replace(tmp, args.cache)
        except OSError:
            pass

    return {"recordings": recordings}


def cmd_doctor(args):
    ok = True
    try:
        model = open("/sys/firmware/devicetree/base/model").read().strip("\0\n")
    except OSError:
        model = "unknown"
    print(f"board:        {model}")
    for dev in ("/dev/mpp_service", "/dev/rga", "/dev/dri/renderD128"):
        print(f"{dev + ':':<14}{'present' if os.path.exists(dev) else 'MISSING'}")
    caps = ffmpeg_caps()
    print(f"ffmpeg:       {caps.get('version') or caps.get('error') or 'not found'}")
    for kind, names in (("encoders", ("hevc_rkmpp", "h264_rkmpp", "libx265")),
                        ("decoders", ("h264_rkmpp", "hevc_rkmpp")),
                        ("filters", ("scale_rkrga", "overlay_rkrga", "xstack")),
                        ("hwaccels", ("rkmpp",))):
        print(f"{kind + ':':<14}" + "  ".join(f"{n}={'yes' if n in caps[kind] else 'no'}" for n in names))
    try:
        accel = choose_accel(args.accel)
    except RuntimeError as e:
        print(f"accel:        ERROR {e}")
        return 1
    print(f"accel:        {accel}")
    if accel == "software":
        print("              (no hardware encoder - see doc/BMW.md for building ffmpeg-rockchip)")
        ok = False
    if args.no_bench:
        return 0 if ok else 1
    # Benchmark: four synthetic 1080p H.264 camera files -> composite.
    with tempfile.TemporaryDirectory() as d:
        secs = str(args.bench_seconds)
        log(f"generating {secs}s synthetic 1080p camera files for benchmark...")
        enc = "h264_rkmpp" if "h264_rkmpp" in caps["encoders"] else "libx264"
        for cam in CAMERAS:
            p = os.path.join(d, f"2026-01-01_00-00-00_Manual_Camera_{cam}.mp4")
            r = subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                                f"testsrc2=s=1920x1080:r=30:d={secs}", "-c:v", enc,
                                "-b:v", "8M", "-pix_fmt", "yuv420p", p], capture_output=True, text=True)
            if r.returncode:
                print(f"benchmark input generation failed: {r.stderr.strip()[-500:]}")
                return 1
        s = group_clips(find_clips([d]))[0]
        try:
            st = compose_set(s, os.path.join(d, "out.mp4"), accel)
        except RuntimeError as e:
            print(f"benchmark FAILED: {e}")
            return 1
        print(f"benchmark:    4x1080p30 -> {st['output']['width']}x{st['output']['height']} "
              f"{st['output']['codec']}: {st['speed']}x realtime ({st['elapsed_s']}s for {st['duration_s']}s)")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="list clip sets")
    p.add_argument("paths", nargs="+")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("inspect", help="dump MP4 structure")
    p.add_argument("files", nargs="+")
    p.add_argument("-v", "--verbose", action="store_true", help="include the top-level box list")
    p.add_argument("--compact", action="store_true", help="one JSON object per line")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("compose", help="build composites")
    p.add_argument("paths", nargs="+", help="BMW clip files or directories")
    p.add_argument("-o", "--output", required=True, help="output directory")
    p.add_argument("--tree", action="store_true", help="write BMWComposed/<type>/<date>/ subfolders")
    p.add_argument("--accel", choices=("auto", "rkmpp", "rkmpp-enc", "software"))
    p.add_argument("--force", action="store_true", help="overwrite existing outputs")
    p.add_argument("-n", "--dry-run", action="store_true", help="print ffmpeg commands only")
    p.add_argument("--stats-json", help="write per-set timing/probe stats here")
    p.set_defaults(func=cmd_compose)

    p = sub.add_parser("compose-list", help="archiveloop entry point")
    p.add_argument("--root", required=True)
    p.add_argument("--list", required=True)
    p.add_argument("--out-root", required=True)
    p.add_argument("--out-list", required=True)
    p.add_argument("--map", required=True)
    p.add_argument("--accel", choices=("auto", "rkmpp", "rkmpp-enc", "software"))
    p.add_argument("--max-seconds", type=float)
    p.add_argument("--uploaded", help="list of composites already uploaded (relative to --out-root)")
    p.add_argument("--defer", help="write BMW clips to hold back from this upload here")
    p.add_argument("--state", help="JSON file keeping counters between runs")
    p.add_argument("--no-compose", action="store_true",
                   help="only work out which clips to hold back; build no composites")
    p.add_argument("--composites-only", action="store_true",
                   help="raw clips aren't uploaded (BMW_ARCHIVE_RAW=false): hold back the raw "
                        "clips of a set that isn't composed yet instead of letting them through")
    p.add_argument("--live-root", default="/backingfiles/bmw_live",
                   help="bmwlive.py spool directory; recordings it's working on are waited for")
    p.set_defaults(func=cmd_compose_list)

    p = sub.add_parser("prune-raw", help="delete raw clips whose composite is done (BMW_DELETE_RAW)")
    p.add_argument("--root", required=True, help="the car's drive, mounted")
    p.add_argument("--composed-root", default="/backingfiles/bmw_composed")
    p.add_argument("--live-root", default="/backingfiles/bmw_live")
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_prune_raw)

    p = sub.add_parser("weblist", help="JSON list of recordings for the web viewer")
    p.add_argument("--root", default="/mutable/TeslaCam", help="folder holding BMWClips/")
    p.add_argument("--composed-root", default="/backingfiles/bmw_composed")
    p.add_argument("--cache", default="/tmp/bmwcam_durations.json",
                   help="duration cache file, or empty to disable all caching and locking "
                        "(the finished list is kept in <cache>.list, the lock is <cache>.lock)")
    p.add_argument("--snapshots", default="/backingfiles/snapshots",
                   help="snapshot directory; the list is rebuilt when a snapshot is added or released")
    p.add_argument("--lock-wait", type=float, default=120,
                   help="seconds to wait for another run building the list (default %(default)s)")
    p.add_argument("--compact", action="store_true")
    p.set_defaults(func=cmd_weblist)

    p = sub.add_parser("doctor", help="check hardware video support")
    p.add_argument("--accel", choices=("auto", "rkmpp", "rkmpp-enc", "software"))
    p.add_argument("--no-bench", action="store_true")
    p.add_argument("--bench-seconds", type=int, default=10)
    p.set_defaults(func=cmd_doctor)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
