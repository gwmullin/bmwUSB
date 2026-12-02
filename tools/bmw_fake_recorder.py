#!/usr/bin/env python3
"""Simulate the BMW Drive Recorder writing clips, for testing bmw_probe.py
and (later) tailing code without the car.

Each camera's clip is pre-encoded with ffmpeg, then its bytes are written
into the target directory progressively over the clip's duration, using one
of several write strategies the real car might use:

  classic     moov at the end, written at close (ffmpeg default)
  faststart   moov at the start, file written front to back
  fragmented  fragmented MP4 (empty moov + moof/mdat per keyframe)
  prealloc    file created at full size (zeros) first, then filled in
  atclose     written to a hidden temp name, renamed when finished
  car         what the BMW Drive Recorder actually does (probe, Dec 2026):
              fragmented MP4 with ~1 s fragments and an mfra at the end,
              in DriveRecorder/<stamp>_<type>_USB/; use --chunks so each
              write is ~30 s of video, like the car's directory updates

Example:
  bmw_fake_recorder.py /tmp/cam --mode classic --segment 20 --segments 3
"""

import argparse
import datetime
import os
import subprocess
import tempfile
import threading
import time

CAMERAS = ("Front", "Rear", "Left", "Right")


def encode(path, seconds, size, mode, fps):
    movflags = {"faststart": ["-movflags", "+faststart"],
                "fragmented": ["-movflags", "frag_keyframe+empty_moov+default_base_moof"],
                "car": ["-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "-frag_duration", "1000000"]}.get(mode, [])
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=s={size}:r={fps}:d={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-g", str(fps), "-pix_fmt", "yuv420p", *movflags, path], check=True)


def write_progressively(src, dst, seconds, mode, chunk_count, cut_at=1.0):
    data = open(src, "rb").read()
    if cut_at < 1.0:
        # power cut: the car stops part way and never writes the end (mfra)
        data = data[:int(len(data) * cut_at)]
    step = max(1, len(data) // chunk_count)
    target = dst
    if mode == "atclose":
        target = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".tmp")
    with open(target, "wb") as f:
        if mode == "prealloc":
            f.truncate(len(data))
            f.flush()
        for i in range(0, len(data), step):
            f.seek(i)
            f.write(data[i:i + step])
            f.flush()
            os.fsync(f.fileno())
            time.sleep(seconds / chunk_count)
    if mode == "atclose":
        os.rename(target, dst)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("outdir")
    ap.add_argument("--mode", default="classic",
                    choices=("classic", "faststart", "fragmented", "prealloc", "atclose", "car"))
    ap.add_argument("--cameras", default=",".join(CAMERAS))
    ap.add_argument("--type", default="Manual")
    ap.add_argument("--segment", type=int, default=20, help="seconds per clip")
    ap.add_argument("--segments", type=int, default=2)
    ap.add_argument("--size", default="640x360")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--skew", type=float, default=0.3, help="seconds between camera starts")
    ap.add_argument("--chunks", type=int, default=40, help="writes per clip")
    ap.add_argument("--cut-at", type=float, default=1.0,
                    help="stop writing at this fraction of each clip (simulates a power cut)")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    cams = [c.strip().capitalize() for c in args.cameras.split(",")]
    with tempfile.TemporaryDirectory() as tmp:
        srcs = {}
        for cam in cams:
            srcs[cam] = os.path.join(tmp, cam + ".mp4")
            encode(srcs[cam], args.segment, args.size, args.mode, args.fps)
        for _ in range(args.segments):
            stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            threads = []
            for cam in cams:
                folder = args.outdir
                if args.mode == "car":
                    folder = os.path.join(args.outdir, "DriveRecorder", f"{stamp}_{args.type}_USB")
                    os.makedirs(folder, exist_ok=True)
                dst = os.path.join(folder, f"{stamp}_{args.type}_Camera_{cam}.mp4")
                t = threading.Thread(target=write_progressively,
                                     args=(srcs[cam], dst, args.segment, args.mode, args.chunks, args.cut_at))
                t.start()
                threads.append(t)
                time.sleep(args.skew)
            for t in threads:
                t.join()
            print("wrote", stamp, flush=True)


if __name__ == "__main__":
    main()
