#!/usr/bin/env python3
"""boardstats - record the board's own health (doc/BoardStats.md).

Every BOARD_STATS_LIVE_INTERVAL seconds (default 1) it samples what the
board's kernel exposes: CPU use and I/O wait, load average, temperatures, video
encoder and other accelerator load, disk throughput, utilisation and wait
time (iostat), pressure stall times, memory, dirty pages, network traffic,
clock speeds, fan speed and whether the car has the USB drive attached.

Each source is checked for when the recorder starts and left out if the
board or kernel doesn't have it, so the same script runs on a Radxa Zero 3W
(Rockchip vendor kernel), a Raspberry Pi or a development PC.

Where it goes:
  * /tmp/board_stats/live.json (RAM), rewritten every sample: the last 10
    minutes of samples, for the web UI's realtime graph, and the last 15
    minutes of recorded rows.
  * /mutable/board_stats/YYYY-MM-DD.csv (UTC days): one row every
    BOARD_STATS_INTERVAL seconds (default 5), the average of the samples
    taken in that time, appended once a minute (BOARD_STATS_FLUSH) to keep
    SD card writes down. Earlier days are gzipped. Days older than
    BOARD_STATS_KEEP_DAYS (default 7) are deleted, and the oldest ones too
    while the total is over BOARD_STATS_MAX_MB (default 50).

Usage:
    boardstats.py run [--plain]     record (archiveloop starts it)
    boardstats.py probe             list the sources found and print a sample
    boardstats.py web QUERY         JSON for cgi-bin/boardstats.sh:
        since=EPOCH                 live samples newer than EPOCH
        minutes=N[&points=P]        the last N minutes of recorded rows,
                                    averaged down to at most P points
                                    (default 720)

Environment (besides the settings above, for development and tests):
    BOARD_STATS_DIR     history directory (default /mutable/board_stats)
    BOARD_STATS_LIVE    live file (default /tmp/board_stats/live.json)
    BOARD_STATS_ROOT    prefix for /proc and /sys (a fake tree in tests)
"""

import csv
import datetime
import gzip
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse

DEFAULT_DIR = "/mutable/board_stats"
DEFAULT_LIVE = "/tmp/board_stats/live.json"
LIVE_SECONDS = 600          # live samples kept in the live file (the Live view)
ROW_SECONDS = 900           # recorded rows kept there too (at least twice BOARD_STATS_FLUSH)
MAX_POINTS = 720            # default most points a history answer has
EXIT_DISABLED = 3           # archiveloop doesn't restart it after this

ROOT = os.environ.get("BOARD_STATS_ROOT", "")
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
NCPU = os.cpu_count() or 1

PLAIN = False


def log(*parts):
    msg = " ".join(str(p) for p in parts)
    if PLAIN:
        print(f"boardstats: {msg}", flush=True)
    else:
        print(f"{time.strftime('%H:%M:%S')} boardstats: {msg}", flush=True)


def env_number(name, default, minimum=None, maximum=None):
    """A number from the environment, or default if it's unset or not a
    number (a typo in the config shouldn't stop the recorder)."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        log(f"ignoring {name}={raw!r} (not a number), using {default}")
        value = float(default)
    if not math.isfinite(value):
        value = float(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def p(path):
    """A /proc or /sys path, under BOARD_STATS_ROOT if set."""
    return ROOT + path


def read(path, default=None):
    try:
        with open(p(path)) as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return default


def read_int(path, default=None):
    raw = read(path)
    try:
        return int(raw.strip().split()[0])
    except (AttributeError, ValueError, IndexError):
        return default


def listdir(path):
    try:
        return sorted(os.listdir(p(path)))
    except OSError:
        return []


def short_name(name):
    """A column-safe name: 'fde60000.gpu' -> 'gpu', 'soc-thermal' -> 'soc'."""
    name = name.rsplit(".", 1)[-1] if "." in name else name
    name = re.sub(r"[-_]thermal$", "", name)
    name = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower()
    return name or "x"


def unique(name, taken):
    if name not in taken:
        return name
    i = 2
    while f"{name}{i}" in taken:
        i += 1
    return f"{name}{i}"


# ---------------------------------------------------------------------------
# What each column is
# ---------------------------------------------------------------------------

# (id, title, unit), in the order the web UI shows them
GROUPS = [
    ("cpu", "CPU usage", "%"),
    ("load", "Load average", ""),
    ("temp", "Temperature", "°C"),
    ("encoder", "Video encoder", "%"),
    ("accel", "Other accelerators", "%"),
    ("pressure", "Time stalled waiting (PSI)", "%"),
    ("disk_util", "Disk busy (iostat %util)", "%"),
    ("disk_await", "Disk wait per request (iostat await)", "ms"),
    ("disk_tp", "Disk throughput", "MB/s"),
    ("disk_iops", "Disk requests", "IO/s"),
    ("mem", "Memory", "%"),
    ("dirty", "Data waiting to be written", "MB"),
    ("space", "Space used", "%"),
    ("net", "Network", "kB/s"),
    ("freq", "Clock speed", "MHz"),
    ("fan", "Fan", "rpm"),
    ("power", "Voltage", "V"),
    ("status", "Status", ""),
]

FIXED = {
    "cpu": ("cpu", "Total"),
    "cpu_user": ("cpu", "User"),
    "cpu_sys": ("cpu", "System + IRQ"),
    "iowait": ("cpu", "I/O wait"),
    "cpu_max": ("cpu", "Busiest core"),
    "load1": ("load", "1 min"),
    "load5": ("load", "5 min"),
    "load15": ("load", "15 min"),
    "procs_blocked": ("load", "Tasks blocked on I/O"),
    "ffmpeg_cpu": ("encoder", "ffmpeg (share of all CPU cores)"),
    "psi_cpu": ("pressure", "CPU (some)"),
    "psi_io": ("pressure", "I/O (some)"),
    "psi_io_full": ("pressure", "I/O (full)"),
    "psi_mem": ("pressure", "Memory (some)"),
    "mem_used": ("mem", "RAM used"),
    "swap_used": ("mem", "Swap used"),
    "mem_dirty": ("dirty", "Dirty"),
    "mem_writeback": ("dirty", "Writeback"),
    "fan_rpm": ("fan", "Fan"),
    "core_v": ("power", "Core"),
    "h264_mhz": ("freq", "H.264 block"),
    "usb_host": ("status", "Car has the drive"),
    "throttled": ("status", "Throttled (vcgencmd flags)"),
}

PATTERNS = [
    (r"temp_(.+)", "temp", "{0}"),
    (r"cpu(\d*)_mhz", "freq", "CPU{0}"),
    (r"mpp_(.+)_load", "accel", "{0} load (MPP)"),
    (r"mpp_(.+)_util", "accel", "{0} busy (MPP)"),
    (r"mpp_(.+)", "accel", "{0} (MPP)"),
    (r"rga_(.+)", "accel", "RGA {0}"),
    (r"dvf_(.+)_load", "accel", "{0} load"),
    (r"dvf_(.+)_mhz", "freq", "{0}"),
    (r"io_(.+)_rd", "disk_tp", "{0} read"),
    (r"io_(.+)_wr", "disk_tp", "{0} write"),
    (r"io_(.+)_util", "disk_util", "{0}"),
    (r"io_(.+)_await", "disk_await", "{0}"),
    (r"io_(.+)_iops", "disk_iops", "{0}"),
    (r"net_(.+)_rx", "net", "{0} in"),
    (r"net_(.+)_tx", "net", "{0} out"),
    (r"df_(.+)", "space", "/{0}"),
]


# Friendlier names for common device and sensor names
NICE = {
    "soc": "SoC", "cpu": "CPU", "gpu": "GPU", "npu": "NPU", "dmc": "Memory bus (dmc)",
    "ddr": "Memory", "bigcore0": "Big cores 0", "bigcore1": "Big cores 1", "littlecore": "Little cores",
    "center": "Centre", "rkvenc": "Encoder (rkvenc)", "vepu": "Encoder (vepu)",
    "rkvdec": "Decoder (rkvdec)", "vdpu": "Decoder (vdpu)", "jpegd": "JPEG decoder",
    "jpege": "JPEG encoder", "iep": "Deinterlacer (iep)",
}


# Video encoders (their own chart); MPP names on Rockchip
ENCODER = re.compile(r"(rkvenc|vepu|venc|jpege|h26\de)")
# Video blocks whose devfreq "load" isn't real (100 % on an idle RK3566);
# MPP's own counters cover them
VIDEO_BLOCK = re.compile(r"(rkvenc|rkvdec|vepu|vdpu|venc|vdec|jpeg|iep)")


def nice(name):
    return NICE.get(name, name)


def describe(col):
    """{group, label, unit} for a column."""
    units = {g: u for g, _, u in GROUPS}
    if col in FIXED:
        group, label = FIXED[col]
    else:
        group, label = "status", col
        for pattern, g, fmt in PATTERNS:
            m = re.fullmatch(pattern, col)
            if m:
                group, label = g, fmt.format(*(nice(x) for x in m.groups()))
                if group == "accel" and col.startswith("mpp_") and ENCODER.search(col):
                    group = "encoder"
                if label == "/root":
                    label = "/ (root)"
                break
    return {"group": group, "label": label, "unit": units.get(group, "")}


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
# Each has probe() (is it on this board?), sample(dt) -> {column: value}
# (dt: seconds since the last sample, None on the first) and an optional
# close(). Counters become rates, so the first sample of those is empty.

class Cpu:
    name = "cpu (/proc/stat)"

    def __init__(self):
        self.prev = None

    def probe(self):
        return self.read() is not None

    def read(self):
        raw = read("/proc/stat")
        if not raw:
            return None
        cpus, extra = {}, {}
        for line in raw.splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0].startswith("cpu"):
                try:
                    cpus[parts[0]] = [int(x) for x in parts[1:9]] + [0] * (8 - len(parts[1:9]))
                except ValueError:
                    continue
            elif parts[0] in ("procs_running", "procs_blocked"):
                extra[parts[0]] = int(parts[1])
        return (cpus, extra) if "cpu" in cpus else None

    @staticmethod
    def usage(now, before):
        d = [a - b for a, b in zip(now, before)]
        total = sum(d)
        if total <= 0:
            return None
        user, nice, system, idle, iowait, irq, softirq, steal = d
        return {
            "busy": 100.0 * (total - idle - iowait) / total,
            "user": 100.0 * (user + nice) / total,
            "sys": 100.0 * (system + irq + softirq) / total,
            "iowait": 100.0 * iowait / total,
        }

    def sample(self, dt):
        cur = self.read()
        if not cur:
            return {}
        cpus, extra = cur
        out = {}
        if self.prev:
            pc = self.prev
            u = self.usage(cpus["cpu"], pc["cpu"])
            if u:
                out.update(cpu=u["busy"], cpu_user=u["user"], cpu_sys=u["sys"], iowait=u["iowait"])
            cores = [self.usage(v, pc[k]) for k, v in cpus.items() if k != "cpu" and k in pc]
            cores = [c["busy"] for c in cores if c]
            if cores:
                out["cpu_max"] = max(cores)
        if "procs_blocked" in extra:
            out["procs_blocked"] = extra["procs_blocked"]
        self.prev = cpus
        return out


class Load:
    name = "load average (/proc/loadavg)"

    def probe(self):
        return bool(self.sample(None))

    def sample(self, dt):
        raw = read("/proc/loadavg")
        try:
            a, b, c = (float(x) for x in raw.split()[:3])
        except (AttributeError, ValueError):
            return {}
        return {"load1": a, "load5": b, "load15": c}


class Thermal:
    name = "temperatures (/sys/class/thermal)"

    def __init__(self):
        self.zones = {}         # column -> temp path

    def probe(self):
        for z in listdir("/sys/class/thermal"):
            if not z.startswith("thermal_zone"):
                continue
            path = f"/sys/class/thermal/{z}/temp"
            if read_int(path) is None:
                continue
            kind = (read(f"/sys/class/thermal/{z}/type") or z).strip()
            col = unique("temp_" + short_name(kind), self.zones)
            self.zones[col] = path
        return bool(self.zones)

    def sample(self, dt):
        out = {}
        for col, path in self.zones.items():
            v = read_int(path)
            if v is not None:
                # most report milli-degrees; a few report degrees
                out[col] = v / 1000.0 if abs(v) > 1000 else float(v)
        return out


class Fan:
    name = "fan (/sys/class/hwmon)"

    def __init__(self):
        self.path = None

    def probe(self):
        for h in listdir("/sys/class/hwmon"):
            for f in listdir(f"/sys/class/hwmon/{h}"):
                if re.fullmatch(r"fan\d+_input", f):
                    self.path = f"/sys/class/hwmon/{h}/{f}"
                    return True
        return False

    def sample(self, dt):
        v = read_int(self.path)
        return {} if v is None else {"fan_rpm": v}


class CpuFreq:
    name = "CPU clock (cpufreq)"

    def __init__(self):
        self.policies = {}      # column -> path

    def probe(self):
        pols = [x for x in listdir("/sys/devices/system/cpu/cpufreq") if x.startswith("policy")]
        pols = [x for x in pols if read_int(f"/sys/devices/system/cpu/cpufreq/{x}/scaling_cur_freq")]
        for x in pols:
            col = "cpu_mhz" if len(pols) == 1 else f"cpu{x[6:]}_mhz"
            self.policies[col] = f"/sys/devices/system/cpu/cpufreq/{x}/scaling_cur_freq"
        return bool(self.policies)

    def sample(self, dt):
        out = {}
        for col, path in self.policies.items():
            v = read_int(path)
            if v is not None:
                out[col] = v / 1000.0
        return out


class Memory:
    name = "memory (/proc/meminfo)"

    def probe(self):
        return bool(self.sample(None))

    def sample(self, dt):
        raw = read("/proc/meminfo")
        if not raw:
            return {}
        m = {}
        for line in raw.splitlines():
            k, _, v = line.partition(":")
            try:
                m[k] = int(v.split()[0])        # kB
            except (ValueError, IndexError):
                pass
        out = {}
        total = m.get("MemTotal")
        if total:
            avail = m.get("MemAvailable", m.get("MemFree", 0) + m.get("Cached", 0))
            out["mem_used"] = 100.0 * (total - avail) / total
        if m.get("SwapTotal"):
            out["swap_used"] = 100.0 * (m["SwapTotal"] - m.get("SwapFree", 0)) / m["SwapTotal"]
        if "Dirty" in m:
            out["mem_dirty"] = m["Dirty"] / 1024.0
        if "Writeback" in m:
            out["mem_writeback"] = m["Writeback"] / 1024.0
        return out


class Disks:
    """iostat's numbers from /proc/diskstats, for each physical disk."""
    name = "disks (/proc/diskstats)"
    SKIP = re.compile(r"^(loop|ram|zram|dm-|md|sr|fd|nbd|mtdblock)|^mmcblk\d+(boot\d+|rpmb)$")

    def __init__(self):
        self.devices = {}       # kernel name -> column name
        self.prev = None

    def read(self):
        raw = read("/proc/diskstats")
        if not raw:
            return None
        out = {}
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) >= 14 and parts[2] in self.devices:
                try:
                    out[parts[2]] = [int(x) for x in parts[3:14]]
                except ValueError:
                    pass
        return out

    def probe(self):
        for dev in listdir("/sys/block"):
            if self.SKIP.search(dev):
                continue
            if not os.path.exists(p(f"/sys/block/{dev}/device")):
                continue
            self.devices[dev] = unique(short_name(dev), set(self.devices.values()))
        return bool(self.devices) and self.read() is not None

    def sample(self, dt):
        cur = self.read()
        out = {}
        if cur is None:
            return out
        if self.prev and dt:
            for dev, now in cur.items():
                before = self.prev.get(dev)
                if not before:
                    continue
                d = [a - b for a, b in zip(now, before)]
                if any(x < 0 for x in d):       # counters reset
                    continue
                reads, _, rsect, rms, writes, _, wsect, wms, _, ticks, _ = d
                col = self.devices[dev]
                ops = reads + writes
                out[f"io_{col}_rd"] = rsect * 512 / 1e6 / dt
                out[f"io_{col}_wr"] = wsect * 512 / 1e6 / dt
                out[f"io_{col}_iops"] = ops / dt
                out[f"io_{col}_util"] = min(100.0, ticks / (dt * 10.0))
                out[f"io_{col}_await"] = (rms + wms) / ops if ops else 0.0
        self.prev = cur
        return out


class Pressure:
    """Share of the time tasks were stalled waiting for CPU, I/O or memory
    (pressure stall information; kernels with CONFIG_PSI)."""
    name = "pressure stall (/proc/pressure)"
    KINDS = (("cpu", "some", "psi_cpu"), ("io", "some", "psi_io"),
             ("io", "full", "psi_io_full"), ("memory", "some", "psi_mem"))

    def __init__(self):
        self.prev = None

    def read(self):
        out = {}
        for res, kind, col in self.KINDS:
            raw = read(f"/proc/pressure/{res}")
            if not raw:
                continue
            for line in raw.splitlines():
                if line.startswith(kind + " "):
                    m = re.search(r"total=(\d+)", line)
                    if m:
                        out[col] = int(m.group(1))
        return out

    def probe(self):
        return bool(self.read())

    def sample(self, dt):
        cur = self.read()
        out = {}
        if self.prev and dt:
            for col, v in cur.items():
                if col in self.prev and v >= self.prev[col]:
                    out[col] = min(100.0, (v - self.prev[col]) / (dt * 1e4))
        self.prev = cur
        return out


class Network:
    name = "network (/proc/net/dev)"

    def __init__(self):
        self.ifaces = {}        # name -> column name
        self.prev = None

    def read(self):
        raw = read("/proc/net/dev")
        if not raw:
            return None
        out = {}
        for line in raw.splitlines():
            name, sep, rest = line.partition(":")
            name = name.strip()
            if sep and name in self.ifaces:
                f = rest.split()
                try:
                    out[name] = (int(f[0]), int(f[8]))
                except (ValueError, IndexError):
                    pass
        return out

    def probe(self):
        for n in listdir("/sys/class/net"):
            if os.path.exists(p(f"/sys/class/net/{n}/device")):
                self.ifaces[n] = unique(short_name(n), set(self.ifaces.values()))
        return bool(self.ifaces) and self.read() is not None

    def sample(self, dt):
        cur = self.read() or {}
        out = {}
        if self.prev and dt:
            for n, (rx, tx) in cur.items():
                if n in self.prev and rx >= self.prev[n][0] and tx >= self.prev[n][1]:
                    col = self.ifaces[n]
                    out[f"net_{col}_rx"] = (rx - self.prev[n][0]) / 1e3 / dt
                    out[f"net_{col}_tx"] = (tx - self.prev[n][1]) / 1e3 / dt
        self.prev = cur
        return out


class Space:
    name = "space used (statvfs)"
    MOUNTS = ("/backingfiles", "/mutable", "/", "/tmp")

    def __init__(self):
        self.mounts = {}

    def probe(self):
        for m in self.MOUNTS:
            path = p(m) if ROOT else m
            if os.path.ismount(path):
                self.mounts["df_" + (short_name(m) if m != "/" else "root")] = path
        return bool(self.mounts)

    def sample(self, dt):
        out = {}
        for col, path in self.mounts.items():
            try:
                st = os.statvfs(path)
            except OSError:
                continue
            if st.f_blocks:
                out[col] = 100.0 * (st.f_blocks - st.f_bfree) / st.f_blocks
        return out


class Mpp:
    """Rockchip MPP (the hardware video encoder and decoders) on the vendor
    kernel. Its load accounting is off until /proc/mpp_service/load_interval
    is set; the recorder turns it on and puts the old value back on exit."""
    name = "Rockchip MPP encoder load (/proc/mpp_service)"
    INTERVAL_MS = 1000
    LINE = re.compile(r"([A-Za-z_]+)\s*[:=]\s*(-?[\d.]+)\s*%")

    def __init__(self):
        self.old_interval = None

    def probe(self):
        if not os.path.isdir(p("/proc/mpp_service")):
            return False
        cur = read_int("/proc/mpp_service/load_interval")
        if cur is not None and cur <= 0:
            try:
                with open(p("/proc/mpp_service/load_interval"), "w") as f:
                    f.write(str(self.INTERVAL_MS))
                self.old_interval = cur
            except OSError as e:
                log(f"couldn't turn on MPP load accounting: {e}")
        return read("/proc/mpp_service/load") is not None

    @classmethod
    def parse(cls, text):
        """'fdf40000.rkvenc load:  12.34% utilization:   8.00%' (one line per
        device) -> {'mpp_rkvenc_load': 12.34, 'mpp_rkvenc_util': 8.0}."""
        out = {}
        for line in (text or "").splitlines():
            pairs = cls.LINE.findall(line)
            if not pairs:
                continue
            dev = short_name(line.split()[0].rstrip(":"))
            for key, value in pairs:
                key = {"utilization": "util", "util": "util"}.get(key.lower(), key.lower())
                try:
                    out[f"mpp_{dev}_{key}"] = float(value)
                except ValueError:
                    pass
        return out

    def sample(self, dt):
        return self.parse(read("/proc/mpp_service/load"))

    def close(self):
        if self.old_interval is not None:
            try:
                with open(p("/proc/mpp_service/load_interval"), "w") as f:
                    f.write(str(self.old_interval))
            except OSError:
                pass


class Rga:
    """Rockchip RGA (scaler used for the composites), vendor kernel."""
    name = "Rockchip RGA load"
    PATHS = ("/proc/rkrga/load", "/sys/kernel/debug/rkrga/load")

    def __init__(self):
        self.path = None

    def probe(self):
        for path in self.PATHS:
            if read(path) is not None:
                self.path = path
                return True
        return False

    @staticmethod
    def parse(text):
        """'scheduler[0]: rga3_core0\\n\\t load = 12%' -> {'rga_rga3_core0': 12}."""
        out, name = {}, None
        for line in (text or "").splitlines():
            m = re.match(r"\s*scheduler\[\d+\]\s*:\s*(\S+)", line)
            if m:
                name = short_name(m.group(1))
                continue
            m = re.match(r"\s*load\s*=\s*(-?[\d.]+)\s*%", line)
            if m and name:
                out[f"rga_{name}"] = float(m.group(1))
                name = None
        return out

    def sample(self, dt):
        return self.parse(read(self.path))


class Devfreq:
    """Load and clock of devices with dynamic frequency scaling (GPU, memory
    controller, NPU). Only the clock of video blocks: their devfreq load
    reads 100 % while idle (Rockchip vendor kernel)."""
    name = "devfreq load (/sys/class/devfreq)"

    def __init__(self):
        self.devs = {}          # column stem -> sysfs dir

    def probe(self):
        for d in listdir("/sys/class/devfreq"):
            base = f"/sys/class/devfreq/{d}"
            if read(f"{base}/load") is None and read_int(f"{base}/cur_freq") is None:
                continue
            self.devs[unique(short_name(d), self.devs)] = base
        return bool(self.devs)

    def sample(self, dt):
        out = {}
        for col, base in self.devs.items():
            m = re.match(r"\s*(\d+)", read(f"{base}/load") or "")
            if m and not VIDEO_BLOCK.search(col):
                out[f"dvf_{col}_load"] = float(m.group(1))
            f = read_int(f"{base}/cur_freq")
            if f:
                out[f"dvf_{col}_mhz"] = f / 1e6
        return out


class Ffmpeg:
    """CPU time used by ffmpeg processes (composites). A proxy for encoder
    activity where the encoder has no load counter, and the software
    encoder's cost where there is no hardware encoder."""
    name = "ffmpeg CPU (/proc/PID/stat)"

    def __init__(self):
        self.prev = {}

    def probe(self):
        return os.path.isdir(p("/proc"))

    def read(self):
        out = {}
        for pid in listdir("/proc"):
            if not pid.isdigit():
                continue
            raw = read(f"/proc/{pid}/stat")
            if not raw:
                continue
            lp, rp = raw.find("("), raw.rfind(")")
            if raw[lp + 1:rp] != "ffmpeg":
                continue
            f = raw[rp + 2:].split()
            try:
                out[pid] = int(f[11]) + int(f[12])     # utime + stime
            except (ValueError, IndexError):
                pass
        return out

    def sample(self, dt):
        cur = self.read()
        out = {}
        if dt:
            ticks = sum(v - self.prev.get(pid, 0) for pid, v in cur.items() if v >= self.prev.get(pid, 0))
            out["ffmpeg_cpu"] = min(100.0, 100.0 * ticks / (CLK_TCK * dt * NCPU))
        self.prev = cur
        return out


class Usb:
    name = "USB gadget state (/sys/class/udc)"

    def __init__(self):
        self.paths = []

    def probe(self):
        self.paths = [f"/sys/class/udc/{u}/state" for u in listdir("/sys/class/udc")]
        return bool(self.paths)

    def sample(self, dt):
        states = [(read(x) or "").strip() for x in self.paths]
        return {"usb_host": 1 if "configured" in states else 0}


class Vcgencmd:
    """Raspberry Pi firmware values: throttling flags, H.264 block clock
    (Pi 4 and earlier have a hardware encoder), core voltage."""
    name = "Raspberry Pi firmware (vcgencmd)"
    slow = True     # three processes: once per recorded row, not every live sample

    def probe(self):
        if ROOT or not shutil.which("vcgencmd"):
            return False
        return bool(self.sample(None))

    @staticmethod
    def run(*args):
        try:
            r = subprocess.run(["vcgencmd", *args], capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.SubprocessError):
            return ""
        return r.stdout.strip() if r.returncode == 0 else ""

    def sample(self, dt):
        out = {}
        m = re.search(r"throttled=(0x[0-9a-fA-F]+)", self.run("get_throttled"))
        if m:
            out["throttled"] = int(m.group(1), 16)
        m = re.search(r"=(\d+)", self.run("measure_clock", "h264"))
        if m:
            out["h264_mhz"] = int(m.group(1)) / 1e6
        m = re.search(r"volt=([\d.]+)", self.run("measure_volts", "core"))
        if m:
            out["core_v"] = float(m.group(1))
        return out


# The order sets the order of the columns, and so of the lines' colours in a
# chart: RGA and devfreq ahead of MPP's mostly idle decoders, ffmpeg after
# the MPP encoders.
SOURCES = [Cpu, Load, Thermal, Rga, Devfreq, Mpp, Ffmpeg, Pressure, Disks, Memory,
           Space, Network, CpuFreq, Fan, Vcgencmd, Usb]


def find_sources(quiet=False):
    found = []
    for cls in SOURCES:
        src = cls()
        try:
            ok = src.probe()
        except Exception as e:      # one odd sysfs file mustn't stop the rest
            log(f"{cls.name}: probe failed: {e}")
            ok = False
        if ok:
            found.append(src)
        elif not quiet:
            log(f"not on this board: {cls.name}")
    return found


def take_sample(sources, dt, cache=None, slow_due=True):
    """One sample from every source. Sources marked slow are only read when
    slow_due; otherwise their last values (kept in cache) are repeated."""
    values = {}
    for src in sources:
        if cache is not None and getattr(src, "slow", False) and not slow_due and src in cache:
            values.update(cache[src])
            continue
        try:
            got = src.sample(dt)
        except Exception as e:
            log(f"{src.name}: {e}")
            got = {}
        if cache is not None:
            cache[src] = got
        values.update(got)
    return values


def combine(samples):
    """One recorded row from the live samples taken in its time: each value's
    average, but status flags (car attached, throttling) are or-ed so a
    short event isn't averaged away."""
    if len(samples) == 1:
        return dict(samples[0])
    sums, counts, flags = {}, {}, {}
    for v in samples:
        for k, x in v.items():
            if k not in sums and k not in flags:
                if describe(k)["group"] == "status":
                    flags[k] = None
                else:
                    sums[k], counts[k] = 0.0, 0
            if x is None:
                continue
            if k in flags:
                flags[k] = (flags[k] or 0) | int(x)
            else:
                sums[k] += x
                counts[k] += 1
    out = {}
    for v in samples:           # first-seen order, so the columns stay put
        for k in v:
            if k in out:
                continue
            if k in flags:
                out[k] = flags[k]
            else:
                out[k] = sums[k] / counts[k] if counts[k] else None
    return out


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def compact(v):
    """A live-file value: floats to 2 decimals, as in the day files."""
    return round(v, 2) if isinstance(v, float) else v


class LiveTable:
    """The last `seconds` of samples for the live file. Each is turned into
    JSON once, not every time the file is rewritten (every second), unless
    the columns change."""

    def __init__(self, seconds, time_digits):
        self.seconds = seconds
        self.digits = time_digits
        self.items = []         # [t, {col: v}, json text]
        self.cols = []
        self.seen = {}          # col -> when a sample last had it

    def add(self, t, values):
        self.items.append([t, values, None])
        cutoff = t - self.seconds
        while self.items and self.items[0][0] < cutoff:
            self.items.pop(0)
        for k in values:
            self.seen[k] = t
        new = [k for k in values if k not in self.cols]
        gone = [k for k in self.cols if self.seen[k] < cutoff]
        if new or gone:
            for k in gone:
                del self.seen[k]
            self.cols = [k for k in self.cols if k not in gone] + new
            for it in self.items:
                it[2] = None

    def columns(self):
        return ["t"] + self.cols

    def json(self):
        for it in self.items:
            if it[2] is None:
                t = round(it[0], self.digits) if self.digits else int(round(it[0]))
                it[2] = json.dumps([t] + [compact(it[1].get(c)) for c in self.cols],
                                   separators=(",", ":"))
        return "[" + ",".join(it[2] for it in self.items) + "]"


def fmt(v):
    if v is None:
        return ""
    if isinstance(v, int) or float(v).is_integer():
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def day_of(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv(\.gz)?$")


def day_files(directory):
    """[(day, path)] oldest first; a day's .csv is preferred over its .gz
    only if both exist (compression was interrupted)."""
    files = {}
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    for n in names:
        m = DAY_FILE.match(n)
        if m and (m.group(1) not in files or not m.group(2)):
            files[m.group(1)] = os.path.join(directory, n)
    return sorted(files.items())


class Recorder:
    """Takes a live sample every live_interval seconds. The last LIVE_SECONDS
    of them go in the live file; every interval seconds their average becomes
    a recorded row, kept in the live file for ROW_SECONDS and appended to the
    day's CSV every flush_s seconds."""

    def __init__(self, directory, live_path, interval, live_interval=None, flush_s=60,
                 keep_days=7, max_mb=50):
        self.directory = directory
        self.live_path = live_path
        self.interval = interval
        self.live_interval = min(live_interval or interval, interval)
        self.per_row = max(1, int(round(interval / self.live_interval)))
        self.flush_s = flush_s
        self.keep_days = keep_days
        self.max_mb = max_mb
        self.live = LiveTable(LIVE_SECONDS, 1)      # live samples
        self.window = []        # [(t, {col: v})] live samples toward the next row
        # recorded rows, whole seconds as on disk, until they're surely there
        self.rows = LiveTable(max(ROW_SECONDS, 2 * flush_s), 0)
        self.pending = []       # recorded rows not yet on disk
        self.columns = {}       # day -> columns of the header last written
        self.last_flush = time.monotonic()
        os.makedirs(directory, exist_ok=True)
        if os.path.dirname(live_path):
            os.makedirs(os.path.dirname(live_path), exist_ok=True)
        self.compress_old()
        self.prune()

    def add(self, t, values):
        """A live sample, taken at t."""
        if self.window and t - self.window[-1][0] > 2.5 * self.live_interval:
            self.end_row()      # suspended or very late: don't mix it in
        self.live.add(t, values)
        self.window.append((t, values))
        if len(self.window) >= self.per_row:
            self.end_row()
        self.write_live()
        if time.monotonic() - self.last_flush >= self.flush_s:
            self.flush()

    def end_row(self):
        if not self.window:
            return
        t = self.window[-1][0]
        row = combine([v for _, v in self.window])
        self.window = []
        self.rows.add(t, row)
        self.pending.append((t, row))

    def write_live(self):
        head = json.dumps({"interval": self.interval, "live_interval": self.live_interval,
                           "updated": time.time(), "columns": self.live.columns(),
                           "row_columns": self.rows.columns()}, separators=(",", ":"))
        text = f'{head[:-1]},"samples":{self.live.json()},"rows":{self.rows.json()}}}'
        tmp = self.live_path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.live_path)

    def flush(self):
        self.last_flush = time.monotonic()
        if not self.pending:
            return
        by_day = {}
        for t, v in self.pending:
            by_day.setdefault(day_of(t), []).append((t, v))
        today = day_of(time.time())
        for day, rows in sorted(by_day.items()):
            path = os.path.join(self.directory, f"{day}.csv")
            if day != today and os.path.exists(path + ".gz") and not os.path.exists(path):
                continue        # the clock went back into an archived day: skip it
            try:
                with open(path, "a", newline="") as f:
                    w = csv.writer(f)
                    for t, v in rows:
                        cols = list(v)
                        if self.columns.get(day) != cols:
                            w.writerow(["t"] + cols)
                            self.columns[day] = cols
                        w.writerow([int(round(t))] + [fmt(v[c]) for c in cols])
            except OSError as e:
                log(f"couldn't write {path}: {e}")
                return          # keep pending; try again next time
        self.pending = []
        if len(by_day) > 1 or today not in by_day:
            self.compress_old()
            self.prune()

    def compress_old(self):
        today = day_of(time.time())
        for day, path in day_files(self.directory):
            if day >= today or not path.endswith(".csv"):
                continue
            try:
                with open(path, "rb") as src, gzip.open(path + ".gz.tmp", "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(path + ".gz.tmp", path + ".gz")
                os.unlink(path)
                self.columns.pop(day, None)
            except OSError as e:
                log(f"couldn't compress {path}: {e}")

    def prune(self):
        files = day_files(self.directory)
        cutoff = day_of(time.time() - self.keep_days * 86400)
        sizes = {}
        for _, path in files:
            try:
                sizes[path] = os.path.getsize(path)
            except OSError:
                sizes[path] = 0
        total = sum(sizes.values())
        today = day_of(time.time())
        for day, path in files:
            if day == today:
                continue
            if day < cutoff or total > self.max_mb * 1e6:
                try:
                    os.unlink(path)
                    total -= sizes[path]
                except OSError:
                    pass

    def close(self):
        self.end_row()
        self.flush()


# ---------------------------------------------------------------------------
# Reading back (the web UI)
# ---------------------------------------------------------------------------

def read_day(path):
    """Yield (columns, row) from one day file; rows are lists of floats/None
    with t first."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", newline="") as f:
            cols = None
            for row in csv.reader(f):
                if not row:
                    continue
                if row[0] == "t":
                    cols = row
                    continue
                if not cols:
                    continue
                try:
                    vals = [float(x) if x != "" else None for x in row]
                except ValueError:
                    continue        # torn line after a power cut
                if len(vals) == len(cols):
                    yield cols, vals
    except (OSError, EOFError, gzip.BadGzipFile, UnicodeDecodeError):
        return


def read_live(live_path):
    try:
        with open(live_path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Collect:
    """Accumulates samples into the answer: one column list and, when
    downsampling, averages per bucket."""

    def __init__(self, start, step):
        self.start = start
        self.step = step
        self.cols = ["t"]
        self.index = {"t": 0}
        self.rows = {}          # key -> [sums], [counts]

    def add(self, cols, vals):
        idx = []
        for c in cols:
            if c not in self.index:
                self.index[c] = len(self.cols)
                self.cols.append(c)
            idx.append(self.index[c])
        t = vals[0]
        # buckets on whole multiples of step, so they don't shift between refreshes
        key = int(t // self.step) if self.step else t
        slot = self.rows.get(key)
        if slot is None:
            slot = self.rows[key] = ({}, {})
        sums, counts = slot
        for i, v in zip(idx, vals):
            if v is not None:
                sums[i] = sums.get(i, 0.0) + v
                counts[i] = counts.get(i, 0) + 1

    def result(self):
        out = []
        for key in sorted(self.rows):
            sums, counts = self.rows[key]
            row = [None] * len(self.cols)
            for i, s in sums.items():
                row[i] = round(s / counts[i], 3)
            if row[0] is not None:
                row[0] = round(row[0], 1)
            out.append(row)
        return out


def meta(cols):
    return {c: describe(c) for c in cols if c != "t"}


def query(directory, live_path, since=None, minutes=None, points=MAX_POINTS, now=None):
    now = time.time() if now is None else now
    live = read_live(live_path)
    interval = (live or {}).get("interval") or env_number("BOARD_STATS_INTERVAL", 5, 1)
    live_interval = (live or {}).get("live_interval") or interval
    running = bool(live) and now - live.get("updated", 0) < max(30, 3 * interval)

    if minutes is not None:
        start = now - minutes * 60
        step = minutes * 60 / points if minutes * 60 / interval > points else 0
    else:
        start = since or 0
        step = 0
    acc = Collect(start, step)

    # history: the day files and the recorded rows not yet in them; live:
    # the live samples
    lc = (live or {}).get("row_columns" if minutes is not None else "columns") or []
    live_ts = set()
    live_rows = []
    for row in (live or {}).get("rows" if minutes is not None else "samples") or []:
        if len(row) == len(lc) and row[0] > start:
            live_ts.add(int(round(row[0])))
            live_rows.append(row)

    if minutes is not None:
        first, last = day_of(start), day_of(now)
        for day, path in day_files(directory):
            if day < first or day > last:
                continue
            for cols, vals in read_day(path):
                if start < vals[0] <= now + 60 and int(vals[0]) not in live_ts:
                    acc.add(cols, vals)
    for row in live_rows:
        acc.add(lc, row)

    return {
        "now": now,
        "interval": interval if minutes is not None else live_interval,   # of these samples
        "record_interval": interval,
        "live_interval": live_interval,
        "step": step,
        "ncpu": NCPU,
        "running": running,
        "groups": [{"id": g, "title": t, "unit": u} for g, t, u in GROUPS],
        "columns": acc.cols,
        "meta": meta(acc.cols),
        "samples": acc.result(),
    }


def web(qs, directory=None, live_path=None):
    directory = directory or os.environ.get("BOARD_STATS_DIR", DEFAULT_DIR)
    live_path = live_path or os.environ.get("BOARD_STATS_LIVE", DEFAULT_LIVE)
    args = urllib.parse.parse_qs(qs or "", keep_blank_values=True, max_num_fields=5)

    def number(name, lo, hi):
        if name not in args:
            return None
        v = float(args[name][0])
        if not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"{name} out of range")
        return v

    unknown = set(args) - {"since", "minutes", "points"}
    if unknown:
        raise ValueError("unknown parameter " + sorted(unknown)[0])
    since = number("since", 0, 1e11)
    minutes = number("minutes", 1, 60 * 24 * 31)
    points = number("points", 10, 5000)
    if since is None and minutes is None:
        since = 0
    return query(directory, live_path, since=since, minutes=minutes,
                 points=int(points or MAX_POINTS))


# ---------------------------------------------------------------------------
# Fake board for the dev server and tests
# ---------------------------------------------------------------------------

class FakeBoard:
    """Plausible Radxa Zero 3W numbers: idle with bursts of live composing
    (encoder busy, CPU up, disk writes), the car on and off."""

    def __init__(self, seed=1):
        import random
        self.rng = random.Random(seed)

    def sample(self, t):
        r = self.rng
        car = (t // 1800) % 3 != 2              # car on 60 min, off 30
        enc = car and (t // 60) % 3 != 0        # composing 2 min in 3
        wave = math.sin(t / 300.0)
        cpu = (55 if enc else 8 if car else 3) + 6 * wave + r.uniform(-3, 3)
        iow = (6 if enc else 1) + r.uniform(0, 3)
        temp = 48 + (14 if enc else 4 if car else 0) + 2 * wave + r.uniform(-0.5, 0.5)
        mmc_wr = (9 if enc else 1.5 if car else 0.05) + r.uniform(0, 2)
        return {
            "cpu": max(0, cpu), "cpu_user": max(0, cpu * 0.7), "cpu_sys": max(0, cpu * 0.2),
            "iowait": iow, "cpu_max": min(100, cpu * 1.6),
            "load1": 0.2 + (2.4 if enc else 0.3) + 0.3 * wave, "load5": 0.2 + (1.9 if enc else 0.4),
            "load15": 0.3 + (1.4 if car else 0.2),
            "procs_blocked": r.choice((0, 0, 0, 1, 2)) if enc else 0,
            "temp_soc": temp, "temp_gpu": temp - 1.5,
            "rga_rga2": (18 if enc else 0) + (r.uniform(-3, 3) if enc else 0),
            "dvf_gpu_load": r.uniform(0, 2), "dvf_dmc_load": (35 if enc else 8) + r.uniform(-4, 4),
            "mpp_rkvenc_load": (52 if enc else 0) + (r.uniform(-6, 6) if enc else 0),
            "mpp_rkvenc_util": (45 if enc else 0) + (r.uniform(-5, 5) if enc else 0),
            "mpp_vepu_load": 0.0, "mpp_vepu_util": 0.0,
            "mpp_rkvdec_load": 0.0, "mpp_rkvdec_util": 0.0, "mpp_vdpu_load": 0.0, "mpp_vdpu_util": 0.0,
            "mpp_jpegd_load": 0.0, "mpp_jpegd_util": 0.0, "mpp_iep_load": 0.0, "mpp_iep_util": 0.0,
            "ffmpeg_cpu": (22 if enc else 0) + (r.uniform(-3, 3) if enc else 0),
            "psi_cpu": max(0, (8 if enc else 0.5) + r.uniform(-1, 1)),
            "psi_io": max(0, iow * 1.5 + r.uniform(-1, 1)),
            "psi_io_full": max(0, iow + r.uniform(-1, 1)), "psi_mem": 0.0,
            "io_mmcblk0_rd": (6 if enc else 0.2) + r.uniform(0, 1), "io_mmcblk0_wr": mmc_wr,
            "io_mmcblk0_iops": mmc_wr * 12 + r.uniform(0, 10),
            "io_mmcblk0_util": min(100, mmc_wr * 5 + r.uniform(0, 5)),
            "io_mmcblk0_await": (14 if enc else 3) + r.uniform(0, 6),
            "mem_used": 38 + (12 if enc else 0) + r.uniform(-1, 1),
            "mem_dirty": (24 if enc else 1) + r.uniform(0, 6), "mem_writeback": r.uniform(0, 3 if enc else 0.2),
            "df_backingfiles": 61.2 + (t % 86400) / 86400, "df_mutable": 12.4, "df_root": 71.0,
            "net_wlan0_rx": r.uniform(0, 4) + (0 if car else 300), "net_wlan0_tx": r.uniform(0, 2) + (0 if car else 2500),
            "cpu_mhz": 1800 if enc else r.choice((408, 600, 816)),
            "dvf_dmc_mhz": 1056 if enc else 324, "dvf_gpu_mhz": 200,
            "usb_host": 1 if car else 0,
        }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run():
    if os.environ.get("BOARD_STATS", "true") != "true":
        log("disabled (BOARD_STATS)")
        return EXIT_DISABLED
    interval = env_number("BOARD_STATS_INTERVAL", 5, 1, 3600)
    rec = Recorder(os.environ.get("BOARD_STATS_DIR", DEFAULT_DIR),
                   os.environ.get("BOARD_STATS_LIVE", DEFAULT_LIVE), interval,
                   live_interval=env_number("BOARD_STATS_LIVE_INTERVAL", 1, 1, 3600),
                   flush_s=env_number("BOARD_STATS_FLUSH", 60, 5, 3600),
                   keep_days=env_number("BOARD_STATS_KEEP_DAYS", 7, 1),
                   max_mb=env_number("BOARD_STATS_MAX_MB", 50, 1))
    sources = find_sources()
    log(f"sampling every {rec.live_interval:g}s, recording every {interval:g}s to {rec.directory}: "
        + ", ".join(s.name for s in sources))

    stop = []

    def on_signal(signum, frame):
        stop.append(signum)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    step = rec.live_interval
    cache = {}
    take_sample(sources, None, cache)      # counters' starting point
    last = time.monotonic()
    next_at = last + step
    ticks = 0
    try:
        while not stop:
            time.sleep(max(0.0, next_at - time.monotonic()))
            if stop:
                break
            now = time.monotonic()
            ticks += 1
            values = take_sample(sources, now - last, cache, slow_due=ticks % rec.per_row == 0)
            last = now
            next_at += step
            if next_at < now:       # suspended or very late: don't catch up
                next_at = now + step
            if values:
                rec.add(time.time(), values)
    finally:
        rec.close()
        for s in sources:
            close = getattr(s, "close", None)
            if close:
                close()
    return 0


def probe():
    sources = find_sources()
    print("Found:")
    for s in sources:
        print("  " + s.name)
    take_sample(sources, None)
    time.sleep(1)
    values = take_sample(sources, 1.0)
    print("\nOne sample (1 s):")
    for k, v in values.items():
        d = describe(k)
        print(f"  {k:24} {fmt(v):>10} {d['unit']:5} {d['group']:10} {d['label']}")
    for s in sources:
        close = getattr(s, "close", None)
        if close:
            close()
    return 0


def main(argv=None):
    global PLAIN
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--plain" in argv:
        PLAIN = True
        argv.remove("--plain")
    cmd = argv[0] if argv else ""
    if cmd == "run":
        return run()
    if cmd == "probe":
        return probe()
    if cmd == "web":
        try:
            out = web(argv[1] if len(argv) > 1 else "")
        except ValueError as e:
            print(json.dumps({"error": str(e)}))
            return 1
        sys.stdout.write(json.dumps(out, separators=(",", ":")))
        sys.stdout.write("\n")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
