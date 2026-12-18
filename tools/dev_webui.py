#!/usr/bin/env python3
"""Local development and preview server for the Dashcam USB Web UI.

Serves www/html/ over HTTP with mock CGI endpoints, synthetic BMW and
legacy dashcam MP4 footage, HTTP Range support (for video seeking & log
tailing), and optional Boombox/BLE flags.

Usage:
    python3 tools/dev_webui.py --port 8765
    python3 tools/dev_webui.py --port 8765 --boombox --ble
"""

import argparse
import functools
import http.server
import io
import json
import mimetypes
import os
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import uuid
import zipfile
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HTML_DIR = REPO_ROOT / "www" / "html"
RUN_DIR = REPO_ROOT / "run"

if str(RUN_DIR) not in sys.path:
    sys.path.insert(0, str(RUN_DIR))

import bmwcam  # noqa: E402
import bmwobd  # noqa: E402
import boardstats  # noqa: E402
import dashcam_settings  # noqa: E402
import netcaps  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "tools"))
import netcaps_fake  # noqa: E402

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("image/svg+xml", ".svg")


HAVE_FFMPEG = shutil.which("ffmpeg") is not None
HAVE_VLC = shutil.which("cvlc") is not None


def placeholder(dest: Path):
    """Without ffmpeg or VLC: an empty file, so the UI still lists it (it won't play)."""
    dest.write_bytes(b"")


def write_test_png(dest: Path, tile_w: int, tile_h: int, colors: list, cols: int = 1):
    """A test card: one tile per colour (row by row), each a checkerboard with
    a white border and a yellow centre cross, so zooming and panning show."""
    def rgb(c):
        c = c[2:] if c.startswith("0x") else c
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))

    def tile_row(color, kind, band):
        full, half = bytes(rgb(color)), bytes(v // 2 for v in rgb(color))
        out = bytearray()
        for x in range(tile_w):
            if kind == "border" or x < 6 or x >= tile_w - 6:
                out += b"\xff\xff\xff"
            elif kind == "cross" or abs(x - tile_w // 2) < 3:
                out += b"\xff\xff\x00"
            else:
                out += full if (x // 40 + band) % 2 else half
        return bytes(out)

    def kind(y):
        if y < 6 or y >= tile_h - 6:
            return "border"
        return "cross" if abs(y - tile_h // 2) < 3 else "plain"

    rows_n = (len(colors) + cols - 1) // cols
    cache = {}
    rows = []
    for ry in range(rows_n):
        for y in range(tile_h):
            k, band = kind(y), (y // 40) % 2
            parts = []
            for cx in range(cols):
                c = colors[ry * cols + cx]
                key = (c, k, band)
                if key not in cache:
                    cache[key] = tile_row(c, k, band)
                parts.append(cache[key])
            rows.append(b"\0" + b"".join(parts))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", tile_w * cols, tile_h * rows_n, 8, 2, 0, 0, 0)
    dest.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                     + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))


def vlc_mp4(dest: Path, duration_s: int, colors: list, cols: int = 1):
    """Without ffmpeg: encode a still test card to H.264 with VLC."""
    png = dest.with_suffix(".png")
    write_test_png(png, 640, 360, colors, cols)
    try:
        # no B-frames: Chrome stops after the first frame of VLC's B-frame MP4s
        subprocess.run(["cvlc", "-q", str(png), f"--image-duration={duration_s}", "--image-fps=15",
                        "--sout", "#transcode{vcodec=h264,venc=x264{bframes=0,keyint=15},fps=15,acodec=none}"
                        f":std{{access=file,mux=mp4,dst={dest}}}",
                        "vlc://quit"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        placeholder(dest)
    finally:
        png.unlink(missing_ok=True)


def generate_mp4(dest: Path, duration_s: int, label: str, color: str, with_audio: bool = False):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    if not HAVE_FFMPEG:
        if HAVE_VLC:
            vlc_mp4(dest, duration_s, [color])
        else:
            placeholder(dest)
        return
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=15:d={duration_s}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}"]
    cmd += [
        "-vf", f"drawbox=x=12:y=12:w=180:h=36:color=black@0.6:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "64k", "-shortest"]
    else:
        cmd += ["-an"]
    cmd.append(str(dest))
    subprocess.run(cmd, check=True)


def generate_composite(dest: Path, duration_s: int, cams: list, with_audio: bool = False):
    """A composite like bmwcam.py makes: cams is [(name, colour)] row by row,
    a 2x2 grid for 4, side by side for 2, with its layout note."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    names = [n for n, _ in cams]
    colors = [c for _, c in cams]
    if not HAVE_FFMPEG:
        if HAVE_VLC:
            vlc_mp4(dest, duration_s, colors, cols=2 if len(cams) > 1 else 1)
        else:
            placeholder(dest)
        return
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for c in colors:
        cmd += ["-f", "lavfi", "-i", f"color=c={c}:s=640x360:r=15:d={duration_s}"]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}"]
    labels = "".join(f"[{i}:v]" for i in range(len(cams)))
    stack = ("xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0" if len(cams) == 4
             else f"hstack=inputs={len(cams)}" if len(cams) > 1 else "null")
    cmd += ["-filter_complex", f"{labels}{stack}[v]", "-map", "[v]"]
    if with_audio:
        cmd += ["-map", f"{len(cams)}:a", "-c:a", "aac", "-b:a", "64k", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-metadata", f"comment=Dashcam USB composite; cameras={','.join(names)}; layout={','.join(names)}",
            str(dest)]
    subprocess.run(cmd, check=True)


def generate_wav(dest: Path, duration_s: int = 2):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    if not HAVE_FFMPEG:
        placeholder(dest)
        return
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=523.25:duration={duration_s}",
            str(dest),
        ],
        check=True,
    )


def fake_values(car, t=None):
    """The fake car's values, with the derived ones (like hv_power) added."""
    v = car.values(t)
    for f in bmwobd.FIELDS:
        if f.compute:
            v[f.key] = f.compute(v)
    return v


def write_mock_telemetry(composite: Path, stamp: str, event_type: str, duration: float):
    json_path, _ = bmwobd.sidecar_paths(str(composite))
    if os.path.exists(json_path):
        return
    car = bmwobd.FakeCar()
    start = bmwobd.start_epoch(bmwcam.datetime.datetime.strptime(stamp, "%Y-%m-%d_%H-%M-%S"))
    brake = bmwobd.BrakeEstimator()
    samples = []
    t = 0.0
    while t <= duration:
        # 8 s into the fake drive's braking phase, so BRAKE shows up
        v = {k: round(x, 2) for k, x in fake_values(car, t + 30).items()}
        b = brake.update(t, v)
        if b is not None:
            v["braking"] = b
        samples.append((start + t, v))
        t += 0.2
    data = bmwobd.build_sidecar(samples, start, duration, bmwobd.DEFAULT_RECORD + ["oil_temp", "voltage", "hv_soc", "hv_power"],
                                stamp, event_type)
    Path(json_path).parent.mkdir(parents=True, exist_ok=True)
    Path(json_path).write_text(json.dumps(data))


def seed_mock_workspace(base: Path, boombox: bool):
    cam_root = base / "TeslaCam"
    composed_root = base / "bmw_composed"
    composed_dir = composed_root / "BMWComposed"

    # 1. BMW 4-camera Manual recording with 1s start skew + matching composite
    manual_dir = cam_root / "BMWClips" / "Manual" / "2026-10-07"
    generate_mp4(manual_dir / "2026-10-07_08-27-18_Manual_Camera_Front.mp4", 15, "Front", "0x1d4ed8", with_audio=True)
    generate_mp4(manual_dir / "2026-10-07_08-27-18_Manual_Camera_Left.mp4", 15, "Left", "0x0f766e")
    generate_mp4(manual_dir / "2026-10-07_08-27-19_Manual_Camera_Rear.mp4", 14, "Rear", "0x7c3aed")
    generate_mp4(manual_dir / "2026-10-07_08-27-19_Manual_Camera_Right.mp4", 14, "Right", "0xb45309")

    generate_composite(
        composed_dir / "Manual" / "2026-10-07" / "2026-10-07_08-27-18_Manual_Composite.mp4",
        15,
        [("Front", "0x1d4ed8"), ("Rear", "0x7c3aed"), ("Left", "0x0f766e"), ("Right", "0xb45309")],
        with_audio=True,
    )

    # OBD-II telemetry sidecar for it (bmwobd.py's fake drive)
    write_mock_telemetry(composed_dir / "Manual" / "2026-10-07" / "2026-10-07_08-27-18_Manual_Composite.mp4",
                         "2026-10-07_08-27-18", "Manual", 15)

    # 2. BMW 2-camera Accident recording (no composite)
    acc_dir = cam_root / "BMWClips" / "Accident" / "2026-10-08"
    generate_mp4(acc_dir / "2026-10-08_17-12-05_Accident_Camera_Front.mp4", 10, "Front", "0x991b1b")
    generate_mp4(acc_dir / "2026-10-08_17-12-05_Accident_Camera_Rear.mp4", 10, "Rear", "0x9a3412")

    # 3. Orphan BMWComposed Parking recording (raw clips already pruned)
    generate_composite(
        composed_dir / "Parking" / "2026-10-06" / "2026-10-06_18-45-00_Parking_Composite.mp4",
        12,
        [("Front", "0x3f6212"), ("Rear", "0x9a3412")],
    )

    # 4. Legacy SavedClips sequence + event.json
    saved_dir = cam_root / "SavedClips" / "2026-10-05_14-20-00"
    generate_mp4(saved_dir / "2026-10-05_14-20-00-front.mp4", 8, "Front", "0x1e3a8a")
    generate_mp4(saved_dir / "2026-10-05_14-20-00-back.mp4", 8, "Rear", "0x312e81")
    generate_mp4(saved_dir / "2026-10-05_14-20-00-left_repeater.mp4", 8, "Left", "0x134e4a")
    generate_mp4(saved_dir / "2026-10-05_14-20-00-right_repeater.mp4", 8, "Right", "0x701a75")
    (saved_dir / "event.json").write_text(
        json.dumps(
            {
                "timestamp": "2026-10-05T14:20:04",
                "city": "San Francisco, CA",
                "est_lat": 37.7749,
                "est_lon": -122.4194,
                "reason": "user_interaction_dashcam_icon_tapped",
            },
            indent=2,
        )
    )

    # 5. Drive files (Music + optional Boombox)
    music_dir = base / "fs" / "Music"
    generate_wav(music_dir / "Drive Intro.wav", 2)
    generate_wav(music_dir / "RoadTrip" / "Highway Groove.wav", 2)
    if boombox:
        bb_dir = base / "fs" / "Boombox"
        generate_wav(bb_dir / "Chime1.wav", 1)
        generate_wav(bb_dir / "LockChime.wav", 1)

    # 6. Logs and diagnostics
    (base / "archiveloop.log").write_text(
        "Tue Dec  1 20:00:01 PST 2026: Starting archiveloop\n"
        "Tue Dec  1 20:00:05 PST 2026: Found 2 BMW clip sets and 1 SavedClips event\n"
        "Tue Dec  1 20:00:12 PST 2026: Composed 2026-10-07_08-27-18_Manual_Composite.mp4 (2.3x realtime)\n"
        "Tue Dec  1 20:00:18 PST 2026: Archive cycle complete; reconnecting USB gadget\n"
    )
    t = "Tue Dec  1 {} PST 2026: "
    (base / "bmw.log").write_text("".join(t.format(ts) + msg + "\n" for ts, msg in [
        ("19:41:02", "bmwlive: started (interval 2.0s, hardware (rkmpp), stall 30s)"),
        ("19:41:09", "bmwlive: 2026-12-01_19-41-08_Manual: new recording (Front+Rear+Left+Right, in progress)"),
        ("19:42:09", "bmwlive: 2026-12-01_19-41-08_Manual: spooled in the last 60s: Front 60s/42.1MB (+42.1MB), "
                     "Left 60s/41.8MB (+41.8MB), Rear 60s/40.9MB (+40.9MB), Right 60s/41.2MB (+41.2MB)"),
        ("19:42:09", "bmwlive: 2026-12-01_19-41-08_Manual: encoding Front+Rear+Left+Right live (hardware (rkmpp))"),
        ("19:43:11", "bmwlive: 2026-12-01_19-41-08_Manual: ffmpeg exited 0 after 62s"),
        ("19:43:11", "bmwlive: 2026-12-01_19-41-08_Manual: composed 60.0s of video live -> "
                     "BMWComposed/Manual/2026-12-01/2026-12-01_19-41-08_Manual_Composite.mp4 (38.4 MB, encode ran 62s)"),
        ("20:00:01", "archiveloop: Archive is reachable."),
        ("20:00:02", "archiveloop: ==== archive run starting (rsync, BMW_COMPOSE=true, BMW_ARCHIVE_RAW=false, BMW_LIVE=true)"),
        ("20:00:03", "snapshot: snapshot /backingfiles/snapshots/snap-000042/mnt: 12 BMW clip(s) on the car's drive, "
                     "8 new since the last snapshot"),
        ("20:00:05", "bmwcam: compose-list: encoder hardware (rkmpp), raw clips held for composites "
                     "(BMW_ARCHIVE_RAW=false), time budget 1800s, max failures 3, live wait 300s"),
        ("20:00:05", "bmwcam: 8 BMW candidate file(s) in the archive list: Manual 8"),
        ("20:00:05", "bmwcam: ClipSet(2026-12-01_19-41-08 Manual Front+Rear+Left+Right): using the existing composite "
                     "(38.4 MB, written 2026-12-01 19:43:11)"),
        ("20:00:05", "bmwcam: ClipSet(2026-10-07_08-27-18 Manual Front+Rear+Left+Right): no live composite "
                     "(bmwlive.py didn't see it being recorded (board off, or recorded before bmwlive.py "
                     "started)); composing it at archive time"),
        ("20:00:17", "bmwcam: composed ClipSet(2026-10-07_08-27-18 Manual Front+Rear+Left+Right): "
                     "30.0s of video in 12.9s (2.3x realtime), 19.6 MB"),
        ("20:00:17", "bmwcam: compose-list finished in 12s: 8 raw file(s) covered by a composite, 0 held back, "
                     "0 raw BMW file(s) left in the upload list, 2 composite(s) to upload (58.0 MB)"),
        ("20:00:17", "archiveloop: compose-list took 12.4s: 8 raw file(s) mapped to composites, "
                     "2 composite(s) to upload, 0 file(s) held back"),
        ("20:00:18", "upload: rsync: uploading clips: 1 file(s), 31.2 MB from /backingfiles/snapshots/snap-000042/mnt"),
        ("20:00:24", "upload: rsync: clips done after 6.1s: 1 of 1 file(s) uploaded, ~5.11 MB/s"),
        ("20:00:24", "upload:   >f+++++++++ SavedClips/2026-12-01_19-50-12/front.mp4"),
        ("20:00:24", "upload: rsync: uploading BMW composites: 2 file(s), 58.0 MB from /mutable/bmw_archive_stage"),
        ("20:00:35", "upload: rsync: BMW composites done after 11.3s: 2 of 2 file(s) uploaded, ~5.13 MB/s"),
        ("20:00:35", "upload:   rsync: sent 58.01M bytes  received 112 bytes  5.13M bytes/sec"),
        ("20:00:35", "upload:   >f+++++++++ BMWComposed/Manual/2026-10-07/2026-10-07_08-27-18_Manual_Composite.mp4"),
        ("20:00:35", "upload:   >f+++++++++ BMWComposed/Manual/2026-12-01/2026-12-01_19-41-08_Manual_Composite.mp4"),
        ("20:00:36", "archiveloop: upload finished after 17.6s"),
        ("20:00:36", "archiveloop: marked 8 raw BMW file(s) archived (their composite is uploaded); "
                     "0 wait for their composite's upload"),
        ("20:00:37", "archiveloop: ==== archive run finished after 35.2s"),
    ]))
    (base / "dashcam-usb-headless-setup.log").write_text(
        "setup-dashcam-usb: configured Radxa Zero 3W (RK3566)\n"
        "configure-web.sh: nginx and fcgiwrap ready\n"
        "Setup completed successfully\n"
    )
    (base / "diagnostics.txt").write_text(
        "Board: Radxa Zero 3W\n"
        "Kernel: 5.10.160-rockchip\n"
        "Storage: /backingfiles XFS reflink=1 (42 GB free / 118 GB total)\n"
        "USB Gadget: active (cam_disk.bin, music_disk.bin)\n"
    )


# A pretend `setup-dashcam-usb upgrade` for the update dialog: (seconds from
# the start, line). The web server is away while configure-web.sh restarts
# it, and the board is unreachable for a while after the last line.
SETUP_SCRIPT = [
    (0.0, "Started dashcam-usb-websetup.service - /bin/bash /root/bin/setup-dashcam-usb upgrade."),
    (0.6, "preparing for full upgrade"),
    (1.5, "downloading gwmullin/bmwUSB main-dev"),
    (2.4, "curl -L https://github.com/gwmullin/bmwUSB/archive/main-dev.tar.gz"),
    (3.5, "Verifying configuration"),
    (4.2, "verifying that the archive server is reachable"),
    (5.0, "Hit:1 http://deb.debian.org/debian trixie InRelease"),
    (5.4, "Get:2 http://deb.debian.org/debian trixie-updates InRelease [47.1 kB]"),
    (6.1, "Reading package lists... Done"),
    (7.0, "Checking backing files"),
    (8.0, "calling configure.sh"),
    (8.8, "configuring the access point (hostapd + networkd)"),
    (9.5, "configuring automount"),
    (10.0, "configuring nginx"),
    (14.0, "done configuring nginx"),
    (14.6, "configuring ssh"),
    (15.5, "making root filesystem read-only"),
    (16.5, "Reading package lists..."),
    (17.0, "Calculating upgrade..."),
    (18.0, "The following packages will be upgraded:"),
    (18.1, "  libc6 libc-bin nginx-common nginx"),
    (19.5, "Unpacking nginx (1.26.3-3) over (1.26.3-2) ..."),
    (21.0, "Setting up nginx (1.26.3-3) ..."),
    (22.0, "Running post-setup tasks"),
    (22.4, "skipping setup/pi/once/clean_sentry_files_archived (5e1f...)"),
    (23.0, "All done."),
    (23.6, "upgrade finished"),
    (28.8, "rebooting in 1 seconds to apply changes, press ctrl-c to abort"),
    (28.9, "Rebooting"),
]
SETUP_FAILS = [
    (0.0, "Started dashcam-usb-websetup.service - /bin/bash /root/bin/setup-dashcam-usb upgrade."),
    (0.6, "preparing for full upgrade"),
    (1.5, "downloading gwmullin/bmwUSB main-dev"),
    *[(3.0 + 0.6 * i, "'curl -L https://github.com/gwmullin/bmwUSB/archive/main-dev.tar.gz' "
       "failed, retrying") for i in range(20)],
    (15.2, "giving up after 20 tries"),
    (15.3, "curl: (6) Could not resolve host: github.com"),
    (15.4, "dashcam-usb-websetup.service: Main process exited, code=exited, status=1/FAILURE"),
    (15.5, "dashcam-usb-websetup.service: Failed with result 'exit-code'."),
]
NGINX_DOWN = (10.2, 13.0)    # configure-web.sh stops and restarts nginx
SHUTDOWN_SECS = 2            # after the last line, before it stops answering
BOOT_SECS = 15               # unreachable while it reboots
DEV_REBOOT_WAIT = 20         # what setup-log tells the page to wait


class MockState:
    def __init__(self, base: Path, boombox: bool, ble: bool, netstack: str = "netplan",
                 upgrade_fails: bool = False):
        self.base = base
        self.upgrade_fails = upgrade_fails
        self.boot_id = str(uuid.uuid4())
        self.setup_started = None      # time.time() of the pretend setup run
        self.down = None               # (from, until): the board doesn't answer
        self.installed_commit = "c4078b55bcab946eca2aa108d3e17456416a6720"
        self.boombox = boombox
        self.ble = ble
        # Settings › Network: the real netcaps.py on a pretend board
        self.net_system = netcaps_fake.FakeSystem(netcaps_fake.SCENARIOS[netstack])
        self.drives_active = True
        self.start_time = time.time() - 4520
        self.obd_settings = bmwobd.validate_settings({"device": "bt:00:1D:A5:68:98:8B",
                                                      "burnin": ["speed", "braking"]})
        self.fake_car = bmwobd.FakeCar()
        # Settings tab: the real dashcam_settings.py on a copy of the sample
        # config; Wi-Fi, Bluetooth and service actions are faked below.
        conf = base / "dashcam-usb_setup_variables.conf"
        if not conf.exists():
            shutil.copy(REPO_ROOT / "pi-gen-sources" / "00-dashcam-usb-tweaks" / "files" /
                        "dashcam-usb_setup_variables.conf.sample", conf)
        os.environ["DASHCAM_SETTINGS_FILE"] = str(conf)
        os.environ["DASHCAM_SETTINGS_BACKUPS"] = str(base / "settings-backups")
        os.environ["DASHCAM_SETTINGS_NO_REMOUNT"] = "1"
        self.wifi_saved = [
            {"id": "uuid-home", "name": "HomeNet", "ssid": "HomeNet", "active": True, "access_point": False},
            {"id": "uuid-ap", "name": "DASHCAM USB WIFI", "ssid": "DASHCAM USB WIFI", "active": False,
             "access_point": True},
        ]
        self.bt_paired = {"00:1D:A5:68:98:8B"}
        dashcam_settings.sync_primary_wifi = self.sync_primary_wifi
        dashcam_settings.setup_running = self.setup_running
        dashcam_settings.has_network_manager = lambda: netstack == "networkmanager"
        dashcam_settings.netcaps = types.SimpleNamespace(
            wifi_backend=lambda: netcaps.wifi_backend(self.net_system),
            detect=lambda: netcaps.detect(self.net_system))
        self.start_board_stats()
        self.start_obd_log()

    def start_obd_log(self):
        """OBD tab: bmwobd's log files, as the daemon writes them, for two
        earlier drives (each its own boot), then the fake car's values five
        times a second while the mock logger is connected."""
        self.obd_dir = str(self.base / "bmw_obd")
        os.makedirs(self.obd_dir, exist_ok=True)
        now = time.time()

        def drive(boot, start, seconds, hz=5, t0=0.0):
            path = os.path.join(self.obd_dir, f"obd_{boot}_{100:08d}.jsonl")
            if os.path.exists(path):
                return
            car, brake, last = bmwobd.FakeCar(), bmwobd.BrakeEstimator(), {}
            with open(path, "w") as f:
                f.write(json.dumps({"boot": boot, "m": 100, "t": start, "fields": []}) + "\n")
                for i in range(int(seconds * hz)):
                    dt = i / hz
                    f.write(json.dumps({"m": round(100 + dt, 3), "t": round(start + dt, 3),
                                        "v": self.obd_row(car, brake, last, dt, t0 + dt)},
                                       separators=(",", ":")) + "\n")
            os.utime(path, (start + seconds, start + seconds))

        drive("devdrive1", now - 6 * 3600, 40 * 60)
        drive("devdrive2", now - 2 * 3600, 25 * 60, t0=17)
        self.obd_live_path = os.path.join(self.obd_dir, f"obd_devlive{int(now)}_{100:08d}.jsonl")

        def tick():
            car, brake, last = self.fake_car, bmwobd.BrakeEstimator(), {}
            m0 = now - 100
            with open(self.obd_live_path, "a") as f:
                f.write(json.dumps({"boot": f"devlive{int(now)}", "m": 100, "t": now, "fields": []}) + "\n")
                while True:
                    time.sleep(0.2)
                    s = self.obd_settings
                    if not (s["enabled"] and s["device"]):
                        continue
                    t = time.time()
                    row = self.obd_row(car, brake, last, t - now, None)
                    f.write(json.dumps({"m": round(t - m0, 3), "t": round(t, 3), "v": row},
                                       separators=(",", ":")) + "\n")
                    f.flush()

        threading.Thread(target=tick, daemon=True).start()

    def obd_row(self, car, brake, last, t, car_t):
        """One logged sample: the recorded fields due at t (each at its own
        rate, like the daemon), and the braking estimate."""
        record = set(self.obd_settings["record"])
        values = fake_values(car, car_t)
        row = {}
        for f in bmwobd.FIELDS:
            if f.key not in record or f.key not in values:
                continue
            if f.every and t - last.get(f.key, -1e9) < f.every:
                continue
            last[f.key] = t
            row[f.key] = round(values[f.key], 3)
        if "braking" in record:
            b = brake.update(t, {"speed": values["speed"], "accel_pedal": values["accel_pedal"]})
            if b is not None:
                row["braking"] = b
        return row

    def start_board_stats(self):
        """Board tab: boardstats' own Recorder fed by its FakeBoard, with the
        last few hours of history written up front, then a live sample every
        second and a recorded row every 5 s, as on the board."""
        self.board_dir = str(self.base / "board_stats")
        self.board_live = str(self.base / "board_stats_live.json")
        rec = boardstats.Recorder(self.board_dir, self.board_live, 5, live_interval=1, flush_s=60)
        fake = boardstats.FakeBoard()
        now = time.time()
        if not boardstats.day_files(self.board_dir):
            t = now - 4 * 3600
            while t < now:
                live = t >= now - boardstats.LIVE_SECONDS
                off = now - 2.5 * 3600 < t < now - 2.5 * 3600 + 1200    # a 20-minute gap
                if not off:
                    if live:
                        rec.add(t, fake.sample(t))                  # live samples, every second
                    else:
                        rec.pending.append((t, fake.sample(t)))     # recorded rows, quicker than add()
                t += 1 if live else 5
            rec.flush()

        def tick():
            while True:
                time.sleep(1)
                t = time.time()
                rec.add(t, fake.sample(t))

        threading.Thread(target=tick, daemon=True).start()

    def sync_primary_wifi(self, text):
        ssid = dashcam_settings.parse_config(text).get("SSID", {}).get("value")
        if ssid:
            self.wifi_add({"ssid": ssid})
            return [f"Saved Wi-Fi network '{ssid}'; the board joins it when it's in range."]
        return []

    def wifi_add(self, body):
        ssid = body.get("ssid")
        if not ssid:
            raise ValueError("a network name of 1-32 bytes is needed")
        pw = body.get("password") or ""
        if pw and not 8 <= len(pw) <= 63:
            raise ValueError("Wi-Fi passwords are 8-63 characters")
        if not any(n["ssid"] == ssid for n in self.wifi_saved):
            self.wifi_saved.append({"id": f"uuid-{len(self.wifi_saved)}-{ssid}", "name": ssid,
                                    "ssid": ssid, "active": False, "access_point": False})
        return {"ok": True, "notes": [], "saved": self.wifi_saved}

    # -- the pretend setup run and reboot ----------------------------------

    def setup_lines(self):
        return SETUP_FAILS if self.upgrade_fails else SETUP_SCRIPT

    def setup_running(self):
        if self.setup_started is None:
            return False
        return time.time() - self.setup_started < self.setup_lines()[-1][0] + 0.5

    def start_setup(self):
        if self.setup_running():
            raise ValueError("setup is already running")
        self.setup_started = time.time()
        if not self.upgrade_fails:
            end = self.setup_started + SETUP_SCRIPT[-1][0] + SHUTDOWN_SECS
            self.reboot(at=end, then=lambda: setattr(self, "installed_commit", "9f1c2e7d" + "0" * 32))

    def reboot(self, at=None, then=None):
        at = time.time() if at is None else at
        self.down = (at, at + BOOT_SECS)

        def back():
            time.sleep(max(0, at + BOOT_SECS - time.time()))
            self.boot_id = str(uuid.uuid4())
            self.start_time = time.time()
            self.setup_started = None
            if then:
                then()
        threading.Thread(target=back, daemon=True).start()

    def unreachable(self):
        now = time.time()
        if self.down and self.down[0] <= now < self.down[1]:
            return True
        if self.setup_started is not None and not self.upgrade_fails:
            t = now - self.setup_started
            return NGINX_DOWN[0] <= t < NGINX_DOWN[1]
        return False

    def setup_log(self, body):
        cursor = body.get("cursor")
        start = int(cursor) + 1 if cursor else 0
        out = {"running": self.setup_running(), "boot_id": self.boot_id, "more": False,
               "system": "stopping" if self.down and self.down[0] - SHUTDOWN_SECS <= time.time() < self.down[1]
               else "running"}
        if not cursor:
            out["reboot_wait"] = DEV_REBOOT_WAIT
        lines, last = [], cursor
        if self.setup_started is not None:
            elapsed = time.time() - self.setup_started
            for i, (offset, msg) in enumerate(self.setup_lines()):
                if i >= start and offset <= elapsed:
                    lines.append({"t": round(self.setup_started + offset, 3), "m": msg})
                    last = str(i)
        out.update(lines=lines, cursor=last)
        return out

    def version_info(self):
        return {"installed": {"repo": "gwmullin", "repo_name": "bmwUSB", "branch": "main-dev",
                              "commit": self.installed_commit,
                              "installed": int(time.time()) - 9 * 86400},
                "source": dashcam_settings.update_source(),
                "setup_finished": True, "setup_running": self.setup_running()}

    def settings_web(self, action, body):
        ds = dashcam_settings
        if action == "get":
            return ds.web_get()
        if action == "set":
            out = ds.save(body.get("values", {}))
            out["settings"] = ds.web_get()
            return out
        if action == "wifi-scan":
            time.sleep(1.2)
            saved = {n["ssid"] for n in self.wifi_saved}
            nets = [("HomeNet", 82, "WPA2", True, 5180), ("Garage-2G", 64, "WPA2", False, 2437),
                    ("Neighbor's Wi-Fi", 41, "WPA1 WPA2", False, 2412), ("xfinitywifi", 30, "", False, 2462),
                    ("CoffeeShop", 18, "WPA3", False, 5745)]
            return {"networks": [{"ssid": n, "signal": sig, "security": sec, "in_use": use, "freq": f,
                                  "saved": n in saved} for n, sig, sec, use, f in nets]}
        if action == "network":
            time.sleep(0.4)
            return ds.network_info()
        if action == "wifi-saved":
            return {"saved": self.wifi_saved}
        if action == "wifi-add":
            return self.wifi_add(body)
        if action == "wifi-remove":
            hit = [n for n in self.wifi_saved if n["id"] == body.get("id")]
            if not hit:
                raise ValueError("no such saved network")
            if hit[0]["access_point"]:
                raise ValueError("that's the board's own access point; change it under Access point")
            self.wifi_saved.remove(hit[0])
            return {"ok": True, "notes": [], "saved": self.wifi_saved}
        if action == "bt-scan":
            time.sleep(1.5)
            devs = [
                {"address": "00:1D:A5:68:98:8B", "name": "OBDII", "likely_obd": True, "ble": False},
                {"address": "8C:DE:52:11:22:33", "name": "Vgate iCar2", "likely_obd": True, "ble": False},
                {"address": "00:04:3E:9A:BC:DE", "name": "OBDLink CX", "likely_obd": True, "ble": True},
                {"address": "F0:99:B6:44:55:66", "name": "Someone's phone", "likely_obd": False, "ble": False},
                {"address": "D4:11:22:33:44:55", "name": "", "likely_obd": False, "ble": True},
            ]
            for d in devs:
                d["paired"] = d["address"] in self.bt_paired
            return {"devices": devs}
        if action == "bt-pair":
            time.sleep(1)
            self.bt_paired.add(str(body.get("address", "")).upper())
            return {"ok": True, "output": "Pairing successful"}
        if action == "bt-remove":
            self.bt_paired.discard(str(body.get("address", "")).upper())
            return {"ok": True, "output": "Device has been removed"}
        if action == "version":
            return self.version_info()
        if action == "setup-log":
            return self.setup_log(body)
        if action == "update-check":
            time.sleep(0.8)
            commits = [
                {"sha": "9f1c2e7d" + "0" * 32, "message": "Web UI: trigger an update from System",
                 "date": "2026-12-10T18:22:04Z"},
                {"sha": "4ab8d913" + "0" * 32, "message": "bmwobd: record the standard OBD-II EV values",
                 "date": "2026-12-08T09:51:40Z"},
                {"sha": "e03f55aa" + "0" * 32, "message": "Settings tab: change every setting from the web UI",
                 "date": "2026-12-05T21:13:19Z"},
            ]
            if self.installed_commit == commits[0]["sha"]:
                return dict(self.version_info(), latest=commits[0], ahead_by=0, behind_by=0,
                            commits=[], status="up-to-date")
            return dict(self.version_info(), latest=commits[0], ahead_by=len(commits), behind_by=0,
                        commits=commits, status="available")
        if action == "apply":
            # the real apply() starts systemd units; answer as it would
            if body.get("action") == "restart":
                return {"ok": True, "message": "The Dashcam USB service is restarting with the new "
                                               "settings. The car gets its drives back once they've "
                                               "been checked."}
            if body.get("action") == "update":
                self.start_setup()
                return {"ok": True, "message": "Updating: setup is fetching the latest version and "
                                               "will reboot the board when it's done. Follow it in "
                                               "Logs › Setup Log."}
            if body.get("action") == "setup":
                self.start_setup()
                return {"ok": True, "message": "Setup is running (it fetches the latest scripts "
                                               "first). The board reboots when it's done; follow it "
                                               "in Logs › Setup Log."}
            raise ValueError(f"unknown action {body.get('action')}")
        raise ValueError("unknown request")

    def obd_response(self):
        s = self.obd_settings
        state = "connected" if s["enabled"] and s["device"] else "no-device" if s["enabled"] else "disabled"
        values = {k: round(v, 1) for k, v in fake_values(self.fake_car).items() if k in s["record"]}
        if "braking" in s["record"]:
            values["braking"] = 0
        return {
            "settings": s,
            "status": {
                "state": state, "device": s["device"], "elm": "ELM327 v1.5",
                "protocol": "AUTO, ISO 15765-4 (CAN 11/500)",
                "supported": [f.key for f in bmwobd.FIELDS if f.key not in ("oil_temp", "fuel_rate")],
                "values": values if state == "connected" else {},
                "queries_per_second": 11.4, "updated": time.time(),
            },
            "fields": [f.describe() for f in bmwobd.FIELDS],
            "positions": list(bmwobd.POSITIONS),
            "bluetooth": True,
            "ble": True,
            "obd_enabled": True,
        }


def safe_resolve(root: Path, rel: str) -> Path | None:
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    target = (root / rel).resolve()
    root_res = root.resolve()
    if target != root_res and root_res not in target.parents:
        return None
    return target


class DevHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, state: MockState, **kwargs):
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        sys.stderr.write(f"[dev_webui] {self.address_string()} - {format % args}\n")

    def send_json(self, obj, status=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_text(self, text: str, status=200, content_type="text/plain; charset=utf-8"):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def serve_file_with_range(self, file_path: Path):
        if not file_path.is_file():
            self.send_error(404)
            return
        size = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        if not ctype:
            ctype = "application/octet-stream"

        range_hdr = self.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            start_s, _, end_s = spec.partition("-")
            try:
                if start_s == "":
                    suffix = int(end_s)
                    start = max(0, size - suffix)
                    end = size - 1
                else:
                    start = int(start_s)
                    end = int(end_s) if end_s else size - 1
                end = min(end, size - 1)
                if start >= size or start < 0 or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            except ValueError:
                pass

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(file_path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def serve_directory_index(self, dir_path: Path, req_path: str):
        items = sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        rows = []
        if req_path.strip("/") not in ("recordings", "BMWComposed"):
            rows.append('<tr><td><a href="../">Parent directory/</a></td><td>-</td></tr>')
        for item in items:
            suffix = "/" if item.is_dir() else ""
            sz = "-" if item.is_dir() else f"{item.stat().st_size} B"
            href = urllib.parse.quote(item.name) + suffix
            rows.append(f'<tr><td><a href="{href}">{item.name}{suffix}</a></td><td>{sz}</td></tr>')
        html = (
            f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<link rel='stylesheet' href='/fancyindex.css'>"
            f"<title>Index of {req_path}</title></head><body>"
            f"<h1>Index of {req_path}</h1><table id='list'><thead><tr><th>Name</th><th>Size</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></body></html>"
        )
        self.send_text(html, content_type="text/html; charset=utf-8")

    def query_args(self, raw_query: str):
        if not raw_query:
            return []
        return [urllib.parse.unquote_plus(part) for part in raw_query.split("&")]

    def drop_if_unreachable(self):
        """While the pretend board reboots (or its web server restarts), close
        the connection without an answer, as a board that's away would."""
        if self.state.unreachable():
            self.close_connection = True
            return True
        return False

    def do_GET(self):
        if self.drop_if_unreachable():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/cgi-bin/heartbeat.sh":
            self.send_json({"boot_id": self.state.boot_id,
                            "uptime": round(time.time() - self.state.start_time, 2)})
            return

        if path == "/" or path == "/index.html":
            self.serve_file_with_range(HTML_DIR / "index.html")
            return

        if path == "/cgi-bin/config.sh":
            self.send_json(
                {
                    "has_cam": "yes",
                    "has_music": "yes",
                    "has_lightshow": "no",
                    "has_boombox": "yes" if self.state.boombox else "no",
                    "uses_ble": "yes" if self.state.ble else "no",
                    "has_bmw_compose": "yes",
                }
            )
            return

        if path == "/cgi-bin/status.sh":
            self.send_json(
                {
                    "device_model": "Radxa Zero 3W",
                    "hostname": "dashcam-usb",
                    "cpu_temp": "44200",
                    "fan_speed": "N/A",
                    "external_5v": "N/A",
                    "throttled": "0x0",
                    "rtc_batt_v": "N/A",
                    "num_snapshots": "3",
                    "snapshot_oldest": str(int(time.time()) - 86400),
                    "snapshot_newest": str(int(time.time()) - 600),
                    "total_space": str(128 * 1024 * 1024 * 1024),
                    "free_space": str(82 * 1024 * 1024 * 1024),
                    "uptime": f"{time.time() - self.state.start_time:.2f}",
                    "drives_active": "yes" if self.state.drives_active else "no",
                    "archiving_active": "no",
                    "bmw_probe_active": "no",
                    "wifi_ssid": "GarageWiFi",
                    "wifi_freq": "5180000000",
                    "wifi_strength": "58/70",
                    "wifi_ip": "192.168.1.142",
                    "ether_ip": "",
                    "ether_speed": "",
                }
            )
            return

        if path == "/cgi-bin/bmwclips.sh":
            cam_root = self.state.base / "TeslaCam"
            composed_root = self.state.base / "bmw_composed"
            buf = io.StringIO()
            old_stdout = sys.stdout
            sys.stdout = buf
            try:
                ns = argparse.Namespace(
                    root=str(cam_root),
                    composed_root=str(composed_root),
                    cache="",
                    compact=True,
                )
                bmwcam.cmd_weblist(ns)
            finally:
                sys.stdout = old_stdout
            self.send_text(buf.getvalue(), content_type="application/json")
            return

        if path == "/cgi-bin/boardstats.sh":
            try:
                self.send_json(boardstats.web(parsed.query, self.state.board_dir, self.state.board_live))
            except ValueError as e:
                self.send_json({"error": str(e)}, status=400)
            return

        if path == "/cgi-bin/obd.sh":
            if parsed.query.startswith(("since=", "minutes=")):
                try:
                    self.send_json(bmwobd.web_chart(parsed.query, directory=self.state.obd_dir,
                                                    status=self.state.obd_response()["status"],
                                                    settings=self.state.obd_settings))
                except ValueError as e:
                    self.send_json({"error": str(e)}, status=400)
                return
            if parsed.query == "scan":
                time.sleep(1.5)
                self.send_json({"devices": [
                    {"address": "00:1D:A5:68:98:8B", "name": "OBDII", "likely_obd": True},
                    {"address": "8C:DE:52:11:22:33", "name": "Vgate iCar2", "likely_obd": True},
                    {"address": "00:04:3E:9A:BC:DE", "name": "OBDLink CX", "likely_obd": True, "ble": True},
                    {"address": "F0:99:B6:44:55:66", "name": "Someone's phone", "likely_obd": False},
                ]})
                return
            if parsed.query in ("diag", "probe"):
                time.sleep(1 if parsed.query == "probe" else 0)
                out = {"dir": "/backingfiles/bmw_obd/pairing",
                       "reports": ["pair_20261216-201500_482335E50CFC.txt"],
                       "report_name": "pair_20261216-201500_482335E50CFC.txt",
                       "report": "bmwobd pairing report: logger connection (dongle not paired yet) "
                                 "with 48:23:35:E5:0C:FC\nresult: FAILED - BLE connection dropped "
                                 "during setup (EOFError)\n\n====== what happened ======\n"
                                 "+   0.000s bleak: connecting\n+   2.104s bleak: connected\n"
                                 "+   2.950s bleak: step failed error='EOFError: '\n"}
                if parsed.query == "probe":
                    out["probe"] = "====== system ======\n(dev server: no Bluetooth here)"
                self.send_json(out)
                return
            self.send_json(self.state.obd_response())
            return

        if path == "/cgi-bin/settings.sh":
            self.handle_settings(parsed.query or "get", {})
            return

        if path == "/cgi-bin/videolist.sh":
            cam_root = self.state.base / "TeslaCam"
            lines = []
            for p in sorted(cam_root.rglob("*")):
                if p.is_file():
                    lines.append(str(p.relative_to(cam_root)))
            comp_root = self.state.base / "bmw_composed" / "BMWComposed"
            if comp_root.is_dir():
                for p in sorted(comp_root.rglob("*.mp4")):
                    lines.append("BMWComposed/" + str(p.relative_to(comp_root)))
            self.send_text("\n".join(lines) + ("\n" if lines else ""))
            return

        if path == "/cgi-bin/toggledrives.sh":
            self.state.drives_active = not self.state.drives_active
            self.send_json({})
            return

        if path == "/cgi-bin/trigger_sync.sh":
            self.send_text("<html><body><p>Sync triggered</p></body></html>", content_type="text/html")
            return

        if path == "/cgi-bin/diagnose.sh":
            self.send_text("<html><body><p>Diagnostics refreshed</p></body></html>", content_type="text/html")
            return

        if path == "/cgi-bin/reboot.sh":
            self.state.reboot(at=time.time() + 1)
            self.send_text("<html><body><p>Rebooting device</p></body></html>", content_type="text/html")
            return

        if path == "/cgi-bin/randomdata.sh":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(4 * 1024 * 1024))
            self.end_headers()
            block = b"0123456789abcdef" * 4096
            try:
                for _ in range(64):
                    self.wfile.write(block)
            except BrokenPipeError:
                pass
            return

        if path == "/cgi-bin/ls.sh":
            args = self.query_args(parsed.query)
            if not args:
                self.send_text("Invalid path", status=400)
                return
            root = safe_resolve(self.state.base, args[0])
            if not root:
                self.send_text("Invalid path", status=400)
                return
            if len(args) > 2:
                # The real ls.sh joins extra arguments into one path, which
                # then doesn't exist; fail the same way.
                self.send_text("Invalid path", status=400)
                return
            rel = args[1] if len(args) > 1 and args[1] else "."
            target = safe_resolve(root, "." if rel == "." else rel)
            if not target or not target.is_dir():
                self.send_text("Invalid path", status=400)
                return
            lines = []
            for child in sorted(target.iterdir()):
                r = str(child.relative_to(root))
                if child.is_dir():
                    lines.append(f"d:{r}")
                    for sub in sorted(child.iterdir()):
                        if sub.is_dir():
                            lines.append(f"D:{sub.relative_to(root)}")
                else:
                    lines.append(f"f:{r}:{child.stat().st_size}")
            usage = shutil.disk_usage(self.state.base)
            lines.append(f"s:{usage.free}:{usage.total}")
            self.send_text("\n".join(lines) + "\n")
            return

        if path == "/cgi-bin/mkdir.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if args else None
            if not root or len(args) < 2:
                self.send_text("FAILED", status=400)
                return
            # Like the real mkdir.sh, every argument after the root is a
            # directory to create.
            targets = [safe_resolve(root, rel) for rel in args[1:]]
            if not all(targets) or root in targets:
                self.send_text("FAILED", status=400)
                return
            for target in targets:
                target.mkdir(parents=True, exist_ok=True)
            self.send_text("OK\n")
            return

        if path == "/cgi-bin/mv.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if len(args) >= 3 else None
            if not root:
                self.send_text("FAILED", status=400)
                return
            dest = safe_resolve(root, args[-1])
            if not dest:
                self.send_text("FAILED", status=400)
                return
            if len(args) > 3 and not dest.is_dir():
                # mv with several sources needs a directory target.
                self.send_text("FAILED\n")
                return
            for src_rel in args[1:-1]:
                src = safe_resolve(root, src_rel)
                if not src or not src.exists():
                    self.send_text("FAILED\n")
                    return
                target = dest / src.name if dest.is_dir() else dest
                shutil.move(str(src), str(target))
            self.send_text("OK\n")
            return

        if path == "/cgi-bin/cp.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if len(args) == 3 else None
            if not root:
                self.send_text("FAILED", status=400)
                return
            src = safe_resolve(root, args[1])
            dst = safe_resolve(root, args[2])
            if not src or not dst or not src.is_file():
                self.send_text("FAILED\n")
                return
            shutil.copy2(str(src), str(dst))
            self.send_text("OK\n")
            return

        if path == "/cgi-bin/rm.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if len(args) >= 2 else None
            if not root:
                self.send_text("FAILED", status=400)
                return
            for rel in args[1:]:
                target = safe_resolve(root, rel)
                if not target or target == root:
                    self.send_text("FAILED", status=400)
                    return
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
            self.send_text("OK\n")
            return

        if path == "/cgi-bin/download.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if len(args) == 2 else None
            target = safe_resolve(root, args[1]) if root else None
            if not target or not target.is_file():
                self.send_text("Bad request", status=400)
                return
            self.serve_file_with_range(target)
            return

        if path == "/cgi-bin/downloadzip.sh":
            args = self.query_args(parsed.query)
            root = safe_resolve(self.state.base, args[0]) if len(args) >= 2 else None
            if not root:
                self.send_text("Bad request", status=400)
                return
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
                for rel in args[1:]:
                    target = safe_resolve(root, rel)
                    if not target or not target.exists():
                        continue
                    if target.is_file():
                        zf.write(target, arcname=target.name)
                    else:
                        for sub in target.rglob("*"):
                            if sub.is_file():
                                zf.write(sub, arcname=str(sub.relative_to(target.parent)))
            payload = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        # Mock logs and dynamic media mounts
        if path in ("/archiveloop.log", "/bmw.log", "/dashcam-usb-headless-setup.log", "/diagnostics.txt"):
            self.serve_file_with_range(self.state.base / path.lstrip("/"))
            return

        if path.startswith("/BMWComposed/"):
            rel = urllib.parse.unquote(path[len("/BMWComposed/"):])
            target = (self.state.base / "bmw_composed" / "BMWComposed" / rel).resolve()
            if target.is_dir():
                self.serve_directory_index(target, path)
            else:
                self.serve_file_with_range(target)
            return

        if path.startswith("/recordings/"):
            rel = urllib.parse.unquote(path[len("/recordings/"):])
            target = (self.state.base / "TeslaCam" / rel).resolve()
            if target.is_dir():
                self.serve_directory_index(target, path)
            else:
                self.serve_file_with_range(target)
            return

        if path.startswith("/fs/"):
            rel = urllib.parse.unquote(path.lstrip("/"))
            target = safe_resolve(self.state.base, rel)
            if target:
                self.serve_file_with_range(target)
            else:
                self.send_error(404)
            return

        static_rel = urllib.parse.unquote(path.lstrip("/"))
        static_file = safe_resolve(HTML_DIR, static_rel)
        if static_file and static_file.is_file():
            self.serve_file_with_range(static_file)
            return

        self.send_error(404)

    def handle_settings(self, action, body):
        try:
            self.send_json(self.state.settings_web(action, body))
        except (ValueError, OSError) as e:
            self.send_json({"error": str(e)}, status=400)

    def do_POST(self):
        if self.drop_if_unreachable():
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/cgi-bin/settings.sh":
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                self.send_json({"error": "bad request body"}, status=400)
                return
            self.handle_settings(parsed.query or "set", body)
            return
        if parsed.path == "/cgi-bin/obd.sh":
            body = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            try:
                data = json.loads(body or b"{}")
                if parsed.query == "pair":
                    time.sleep(1)
                    self.send_json({"ok": True, "output": "Pairing successful"})
                    return
                if parsed.query == "forget":
                    mac = str(data.get("address") or "48:23:35:E5:0C:FC").upper()
                    self.send_json({"ok": True, "output": f"OBDLink CX ({mac}): forgotten (it had "
                                    "LE bond (long term key); via D-Bus)\nThe logger pairs the "
                                    "dongle again by itself: unplug it and plug it back in, or "
                                    "press Pair."})
                    return
                self.state.obd_settings = bmwobd.validate_settings(data)
            except ValueError as e:
                self.send_json({"error": str(e)}, status=400)
                return
            self.send_json(self.state.obd_response())
            return
        if parsed.path != "/cgi-bin/upload.sh":
            self.send_error(404)
            return
        args = self.query_args(parsed.query)
        root = safe_resolve(self.state.base, args[0]) if len(args) == 2 else None
        dest = safe_resolve(root, args[1]) if root else None
        if not dest:
            self.send_text("FAILED", status=400)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            # Matches upload.sh, which rejects empty bodies.
            self.send_text("FAILED", status=413)
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        self.send_text("OK\n")


class ReusableThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--dir", help="Persistent mock workspace directory (default: temp dir)")
    ap.add_argument("--boombox", action="store_true", help="Enable Boombox drive + LockChime option")
    ap.add_argument("--ble", action="store_true", help="Enable BLE key pairing action")
    ap.add_argument("--upgrade-fails", action="store_true",
                    help="Make Update Now's pretend setup fail instead of rebooting")
    ap.add_argument("--netstack", default="netplan", choices=sorted(netcaps_fake.SCENARIOS),
                    help="Pretend board for Settings › Network (default: netplan, a Radxa on Armbian)")
    args = ap.parse_args()

    cleanup_dir = None
    if args.dir:
        base = Path(args.dir)
        base.mkdir(parents=True, exist_ok=True)
    else:
        cleanup_dir = tempfile.TemporaryDirectory(prefix="dashcam_webui_dev_")
        base = Path(cleanup_dir.name)

    seed_mock_workspace(base, boombox=args.boombox)
    state = MockState(base, boombox=args.boombox, ble=args.ble, netstack=args.netstack,
                      upgrade_fails=args.upgrade_fails)
    handler = functools.partial(DevHandler, state=state)
    server = ReusableThreadingServer((args.host, args.port), handler)
    print(f"Dashcam USB dev server listening on http://{args.host}:{args.port}/ (workspace: {base})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if cleanup_dir:
            cleanup_dir.cleanup()


if __name__ == "__main__":
    main()
