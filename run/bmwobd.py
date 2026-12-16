#!/usr/bin/env python3
"""bmwobd - record vehicle data from an OBD-II dongle alongside the recordings.

A daemon (started by archiveloop) talks to an ELM327-compatible OBD-II dongle
and logs the values chosen in the web UI (speed, RPM, throttle, ...) a few
times a second to /backingfiles/bmw_obd/. For each recording, bmwcam.py and
bmwlive.py then cut the matching stretch out of that log into a sidecar file
next to the composite:

    BMWComposed/<type>/<date>/<stamp>_<type>_Telemetry.json   (web viewer overlay)
    BMWComposed/<type>/<date>/<stamp>_<type>_Composite.srt    (VLC etc. show it as subtitles)

The video itself is left alone, unless some values are also chosen for
burn-in: then they're drawn into the composite by ffmpeg (an ASS subtitle
file and libass), see burnin_ass().

Dongles: Bluetooth Classic (SPP/RFCOMM, e.g. most cheap "ELM327" dongles,
Vgate iCar 2, OBDLink LX/MX), given as "bt:AA:BB:CC:DD:EE:FF" (channel 1) or
"bt:AA:BB:CC:DD:EE:FF@2"; Bluetooth Low Energy (e.g. OBDLink CX, Vgate iCar
Pro BLE) as "ble:AA:BB:CC:DD:EE:FF", which needs the bleak module; Wi-Fi
dongles as "tcp:192.168.0.10:35000"; and serial devices (USB dongles, or
`rfcomm bind`) as "/dev/ttyUSB0" or "/dev/rfcomm0@38400".

Apart from bleak for BLE dongles, only the Python standard library is used.

Timestamps: samples carry both the wall clock and CLOCK_BOOTTIME. The board
has no RTC, and bmwlive.py sets the clock from the car's recordings only once
the first one appears, so samples logged before that have the wrong wall
time. Every sample of a boot is therefore placed using the newest wall-clock
reading of that boot (see TelemetryLog), which corrects them afterwards.

Settings live in /mutable/bmw_obd.json (BMW_OBD_CONFIG), written by the web
UI through cgi-bin/obd.sh; the daemon picks up changes within seconds.

Subcommands:
    run                      the logging daemon
    status                   what the daemon is doing
    sidecar ...              write the sidecar files for a time range
    web get|set|scan|pair|chart  JSON interface for cgi-bin/obd.sh
    emulate                  a fake ELM327 on TCP, for testing without a car

"""

import argparse
import asyncio
import concurrent.futures
import datetime
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bmwcam  # noqa: E402

DEFAULT_CONFIG_PATH = "/mutable/bmw_obd.json"
DEFAULT_LOG_DIR = "/backingfiles/bmw_obd"
DEFAULT_STATUS_PATH = "/tmp/bmwobd_status.json"
EXIT_DISABLED = 3           # archiveloop doesn't restart bmwobd after this

FILE_SECONDS = 3600         # start a new log file after this long
STALE_SECONDS = 5.0         # a value older than this isn't shown any more
STATUS_SECONDS = 1.0        # how often the status file is rewritten
CONFIG_CHECK_SECONDS = 3.0  # how often the config file is checked for changes
POSITIONS = {               # burn-in position -> ASS alignment (numpad layout)
    "bottom-left": 1, "bottom-center": 2, "bottom-right": 3,
    "top-left": 7, "top-center": 8, "top-right": 9,
}


def config_path():
    return bmwcam.env("BMW_OBD_CONFIG", DEFAULT_CONFIG_PATH)


def log_dir():
    return bmwcam.env("BMW_OBD_DIR", DEFAULT_LOG_DIR)


def status_path():
    return bmwcam.env("BMW_OBD_STATUS", DEFAULT_STATUS_PATH)


PLAIN_LOG = False      # --plain: archiveloop adds its own timestamps


def log(*parts):
    """stdout (archiveloop adds it to archiveloop.log) and BMW_LOG_FILE."""
    text = " ".join(str(p) for p in parts)
    if PLAIN_LOG:
        print("bmwobd:", text, flush=True)
    else:
        print(f"{bmwcam.log_stamp()}: bmwobd: {text}", flush=True)
    bmwcam.append_log_file(f"{bmwcam.log_stamp()}: bmwobd: {text}")


def detail(*parts):
    """BMW_LOG_FILE only (stderr when it isn't set)."""
    line = f"{bmwcam.log_stamp()}: bmwobd: " + " ".join(str(p) for p in parts)
    if not bmwcam.append_log_file(line):
        print(line, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# What can be recorded
# ---------------------------------------------------------------------------

class Field:
    """One value: an OBD-II mode 01 PID, or derived from other values."""

    def __init__(self, key, label, short, unit, pid=None, nbytes=1, decode=None, encode=None,
                 every=0.0, decimals=0, imperial=None, template="{s} {v}{u}", needs=(), note="",
                 compute=None):
        self.key = key
        self.label = label          # for the settings page
        self.short = short          # prefix in burn-in/subtitle text
        self.unit = unit            # metric unit; values are always stored metric
        self.pid = pid
        self.nbytes = nbytes
        self.decode = decode        # bytes -> value
        self.encode = encode        # value -> bytes (for the emulator)
        self.every = every          # seconds between reads (0 = every round)
        self.decimals = decimals
        self.imperial = imperial    # (unit, factor, offset)
        self.template = template
        self.needs = needs          # other fields a derived field is computed from
        self.note = note
        self.compute = compute      # {key: value} of the needs -> value (derived fields)

    def describe(self):
        d = {"key": self.key, "label": self.label, "short": self.short, "unit": self.unit,
             "decimals": self.decimals, "derived": self.pid is None}
        if self.imperial:
            d["imperial"] = {"unit": self.imperial[0], "factor": self.imperial[1],
                             "offset": self.imperial[2]}
        if self.pid is not None:
            d["pid"] = f"01{self.pid:02X}"
        if self.note:
            d["note"] = self.note
        return d


def _pct(b):
    return b[0] * 100 / 255


def _pct_enc(v):
    return bytes([max(0, min(255, round(v * 255 / 100)))])


def _temp(b):
    return b[0] - 40


def _temp_enc(v):
    return bytes([max(0, min(255, round(v + 40)))])


def _u8(b):
    return b[0]


def _u8_enc(v):
    return bytes([max(0, min(255, round(v)))])


def _u16(scale):
    return lambda b: (b[0] * 256 + b[1]) / scale


def _u16_enc(scale):
    def enc(v):
        n = max(0, min(65535, round(v * scale)))
        return bytes([n >> 8, n & 255])
    return enc


def _u32(scale):
    return lambda b: int.from_bytes(b[:4], "big") / scale


def _u32_enc(scale):
    def enc(v):
        return max(0, min(0xFFFFFFFF, round(v * scale))).to_bytes(4, "big")
    return enc


# 019A, Hybrid/EV battery system data: A = which of the values are supported,
# B = charging state, CD = pack voltage (1/64 V), EF = pack current (0.1 A,
# signed). Voltage and current are separate fields read with one request.
def _hv_voltage(b):
    return (b[2] * 256 + b[3]) / 64


def _hv_current(b):
    return int.from_bytes(b[4:6], "big", signed=True) / 10


def encode_hv(values):
    """The 6 bytes of a 019A answer (for the emulator)."""
    volts = max(0, min(65535, round(values.get("hv_voltage", 0) * 64)))
    amps = max(-32768, min(32767, round(values.get("hv_current", 0) * 10)))
    return bytes([0x07, 0x00]) + volts.to_bytes(2, "big") + amps.to_bytes(2, "big", signed=True)


# PIDs answered with more than one field's value
PID_ENCODERS = {0x9A: encode_hv}

MPH = ("mph", 0.621371, 0.0)
FAHRENHEIT = ("°F", 1.8, 32.0)
PSI = ("psi", 0.145038, 0.0)

FIELDS = [
    Field("speed", "Vehicle speed", "", "km/h", 0x0D, 1, _u8, _u8_enc, imperial=MPH,
          template="{v} {u}"),
    Field("rpm", "Engine RPM", "", "rpm", 0x0C, 2, _u16(4), _u16_enc(4), template="{v} {u}"),
    Field("throttle", "Throttle position", "THR", "%", 0x11, 1, _pct, _pct_enc),
    Field("accel_pedal", "Accelerator pedal", "PED", "%", 0x49, 1, _pct, _pct_enc,
          note="Pedal position D; many cars rest at 10-20% with the pedal released."),
    Field("braking", "Braking (estimated)", "BRAKE", "", needs=("speed",),
          note="Standard OBD-II has no brake pedal signal. This is on while the car slows "
               "faster than BMW_OBD_BRAKE_DECEL km/h per second (default 5) with the "
               "accelerator released."),
    Field("engine_load", "Engine load", "LOAD", "%", 0x04, 1, _pct, _pct_enc),
    Field("map", "Manifold pressure", "MAP", "kPa", 0x0B, 1, _u8, _u8_enc, imperial=PSI,
          decimals=0),
    Field("maf", "Air flow (MAF)", "MAF", "g/s", 0x10, 2, _u16(100), _u16_enc(100), decimals=1),
    Field("timing_advance", "Timing advance", "ADV", "°", 0x0E, 1,
          lambda b: b[0] / 2 - 64, lambda v: bytes([max(0, min(255, round((v + 64) * 2)))]),
          decimals=1),
    Field("fuel_rate", "Fuel rate", "FUEL", "L/h", 0x5E, 2, _u16(20), _u16_enc(20), every=1,
          decimals=1, imperial=("gal/h", 0.264172, 0.0)),
    Field("coolant_temp", "Coolant temperature", "COOL", "°C", 0x05, 1, _temp, _temp_enc,
          every=5, imperial=FAHRENHEIT),
    Field("oil_temp", "Oil temperature", "OIL", "°C", 0x5C, 1, _temp, _temp_enc, every=5,
          imperial=FAHRENHEIT),
    Field("intake_temp", "Intake air temperature", "IAT", "°C", 0x0F, 1, _temp, _temp_enc,
          every=5, imperial=FAHRENHEIT),
    Field("ambient_temp", "Outside temperature", "OAT", "°C", 0x46, 1, _temp, _temp_enc,
          every=10, imperial=FAHRENHEIT),
    Field("fuel_level", "Fuel level", "FUEL", "%", 0x2F, 1, _pct, _pct_enc, every=10),
    Field("voltage", "12 V battery voltage", "BATT", "V", 0x42, 2, _u16(1000), _u16_enc(1000),
          every=5, decimals=1),
    Field("baro", "Barometric pressure", "BARO", "kPa", 0x33, 1, _u8, _u8_enc, every=30,
          imperial=PSI),
    # electric and hybrid cars
    Field("hv_soc", "High-voltage battery charge", "SOC", "%", 0x5B, 1, _pct, _pct_enc,
          every=10, decimals=1,
          note="\"Hybrid battery pack remaining life\" in OBD-II, the battery's state of "
               "charge. It can differ a little from the figure on the dashboard."),
    Field("hv_voltage", "High-voltage battery voltage", "HV", "V", 0x9A, 6, _hv_voltage,
          every=1, note="The standard OBD-II EV value (019A); not yet confirmed on a real car."),
    Field("hv_current", "High-voltage battery current", "AMP", "A", 0x9A, 6, _hv_current,
          every=1, decimals=1,
          note="From the same OBD-II request as the voltage; not yet confirmed on a real car."),
    Field("hv_power", "High-voltage battery power", "PWR", "kW",
          needs=("hv_voltage", "hv_current"), decimals=1,
          compute=lambda v: v["hv_voltage"] * v["hv_current"] / 1000,
          note="Voltage x current. Driving and regenerative braking have opposite signs."),
    Field("odometer", "Odometer", "ODO", "km", 0xA6, 4, _u32(10), _u32_enc(10), every=60,
          imperial=("mi", 0.621371, 0.0), template="{s} {v} {u}"),
]
FIELD_BY_KEY = {f.key: f for f in FIELDS}
FIELD_ORDER = {f.key: i for i, f in enumerate(FIELDS)}

DEFAULT_RECORD = ["speed", "rpm", "throttle", "accel_pedal", "braking", "engine_load",
                  "coolant_temp"]


def is_supported(field, pids):
    """Whether the car can give field, going by the PIDs it reports."""
    if field.pid is not None:
        return field.pid in pids
    return all(is_supported(FIELD_BY_KEY[k], pids) for k in field.needs)


def to_display(field, value, units):
    """A stored (metric) value in the chosen units."""
    if units == "imperial" and field.imperial:
        _, factor, offset = field.imperial
        return value * factor + offset
    return value


def display_unit(field, units):
    if units == "imperial" and field.imperial:
        return field.imperial[0]
    return field.unit


def format_value(field, value, units="metric"):
    """Text for one value, e.g. '52 km/h', 'THR 34%', 'BRAKE' or '' (not braking)."""
    if field.key == "braking":
        return "BRAKE" if value else ""
    v = to_display(field, value, units)
    text = f"{v:.{field.decimals}f}"
    if text in ("-0", "-0.0"):
        text = text[1:]
    return field.template.format(s=field.short, v=text, u=display_unit(field, units)).strip()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "enabled": True,
    "device": "",
    "record": DEFAULT_RECORD,
    "burnin": [],
    "units": "metric",
    "burnin_position": "bottom-left",
    "srt": True,
}


def validate_settings(d):
    """A complete, checked copy of settings d (missing keys get defaults).
    Raises ValueError for anything it can't accept."""
    if not isinstance(d, dict):
        raise ValueError("settings must be a JSON object")
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    for k in d:
        if k not in DEFAULT_SETTINGS:
            raise ValueError(f"unknown setting {k!r}")
    if "enabled" in d:
        out["enabled"] = bool(d["enabled"])
    if "srt" in d:
        out["srt"] = bool(d["srt"])
    if "device" in d:
        dev = str(d["device"] or "").strip()
        if dev:
            parse_device(dev)          # raises ValueError
        out["device"] = dev
    for k in ("record", "burnin"):
        if k in d:
            if not isinstance(d[k], list):
                raise ValueError(f"{k} must be a list")
            bad = [x for x in d[k] if x not in FIELD_BY_KEY]
            if bad:
                raise ValueError(f"unknown field(s) in {k}: {', '.join(map(str, bad))}")
            out[k] = sorted(set(d[k]), key=FIELD_ORDER.get)
    # values can only be burned in if they're recorded
    out["burnin"] = [k for k in out["burnin"] if k in out["record"]]
    if "units" in d:
        if d["units"] not in ("metric", "imperial"):
            raise ValueError("units must be metric or imperial")
        out["units"] = d["units"]
    if "burnin_position" in d:
        if d["burnin_position"] not in POSITIONS:
            raise ValueError(f"burnin_position must be one of {', '.join(POSITIONS)}")
        out["burnin_position"] = d["burnin_position"]
    return out


def load_settings(path=None):
    """The current settings. BMW_OBD_DEVICE is used while no device is set."""
    path = path or config_path()
    try:
        with open(path) as f:
            settings = validate_settings(json.load(f))
    except (OSError, ValueError):
        settings = validate_settings({})
    if not settings["device"]:
        dev = bmwcam.env("BMW_OBD_DEVICE", "")
        try:
            if dev:
                parse_device(dev)
                settings["device"] = dev
        except ValueError:
            pass
    return settings


def save_settings(settings, path=None):
    path = path or config_path()
    settings = validate_settings(settings)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=1)
    os.replace(tmp, path)
    return settings


# ---------------------------------------------------------------------------
# Talking to the dongle
# ---------------------------------------------------------------------------

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")


def parse_device(spec):
    """('bt', mac, channel) | ('ble', mac, None) | ('tcp', host, port) |
    ('serial', path, baud)."""
    spec = spec.strip()
    if spec.startswith("ble:"):
        mac = spec[4:]
        if not MAC_RE.match(mac):
            raise ValueError(f"not a Bluetooth address: {mac!r}")
        return ("ble", mac.upper(), None)
    if spec.startswith("bt:") or MAC_RE.match(spec.split("@")[0]):
        rest = spec[3:] if spec.startswith("bt:") else spec
        mac, _, ch = rest.partition("@")
        if not MAC_RE.match(mac):
            raise ValueError(f"not a Bluetooth address: {mac!r}")
        try:
            channel = int(ch) if ch else 1
        except ValueError:
            raise ValueError(f"bad RFCOMM channel {ch!r}")
        if not 1 <= channel <= 30:
            raise ValueError(f"bad RFCOMM channel {ch!r}")
        return ("bt", mac.upper(), channel)
    if spec.startswith("tcp:"):
        host, _, port = spec[4:].rpartition(":")
        try:
            port = int(port)
        except ValueError:
            raise ValueError(f"bad port in {spec!r}")
        if not host or not 0 < port < 65536:
            raise ValueError(f"expected tcp:HOST:PORT, got {spec!r}")
        return ("tcp", host, port)
    if spec.startswith("/dev/"):
        path, _, baud = spec.partition("@")
        try:
            baud = int(baud) if baud else 38400
        except ValueError:
            raise ValueError(f"bad baud rate in {spec!r}")
        if ".." in path.split("/"):
            raise ValueError(f"bad device path {spec!r}")
        return ("serial", path, baud)
    raise ValueError(f"unrecognised device {spec!r} (expected bt:MAC, ble:MAC, tcp:HOST:PORT or /dev/...)")


class Transport:
    """Byte stream to the dongle with read timeouts."""

    def __init__(self, fd, closer):
        self.fd = fd
        self._close = closer

    def write(self, data):
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view)
            view = view[n:]

    def read(self, timeout):
        r, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        if not r:
            return b""
        data = os.read(self.fd, 4096)
        if not data:
            raise ConnectionError("dongle closed the connection")
        return data

    def drain(self):
        while True:
            r, _, _ = select.select([self.fd], [], [], 0)
            if not r or not os.read(self.fd, 4096):
                return

    def close(self):
        try:
            self._close()
        except OSError:
            pass


def open_transport(spec, timeout=10.0, abort_if=None):
    kind, a, b = parse_device(spec)
    if kind == "ble":
        return BleTransport(a, timeout=max(timeout, 20.0), abort_if=abort_if)
    if kind == "bt":
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise OSError("this Python has no Bluetooth socket support")
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        s.settimeout(timeout)
        try:
            s.connect((a, b))
        except OSError:
            s.close()
            raise
        s.setblocking(True)
        return Transport(s.fileno(), s.close)
    if kind == "tcp":
        s = socket.create_connection((a, b), timeout=timeout)
        s.setblocking(True)
        return Transport(s.fileno(), s.close)
    import termios
    fd = os.open(a, os.O_RDWR | os.O_NOCTTY)
    try:
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0                                    # iflag
        attrs[1] = 0                                    # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] = 0                                    # lflag
        speed = getattr(termios, f"B{b}", None)
        if speed is None:
            raise ValueError(f"unsupported baud rate {b}")
        attrs[4] = attrs[5] = speed
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except (OSError, ValueError):
        os.close(fd)
        raise
    return Transport(fd, lambda: os.close(fd))


# ---------------------------------------------------------------------------
# Bluetooth Low Energy (bleak)
# ---------------------------------------------------------------------------

# GATT services every device has; never the dongle's data channel
STANDARD_SERVICES = {f"0000{x}-0000-1000-8000-00805f9b34fb" for x in ("1800", "1801", "180a", "180f")}
# services BLE OBD dongles commonly use for their serial data, tried first
KNOWN_SERVICES = [f"0000{x}-0000-1000-8000-00805f9b34fb" for x in ("fff0", "ffe0", "18f0")]
# characteristics BLE OBD dongles trigger on-demand GATT pairing on (OBDLink CX: FFF1 / FFF2)
KNOWN_BLE_NOTIFY = [
    "0000fff1-0000-1000-8000-00805f9b34fb",
    "0000ffe1-0000-1000-8000-00805f9b34fb",
    "00002af0-0000-1000-8000-00805f9b34fb",
    "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
]
KNOWN_BLE_WRITE = [
    "0000fff2-0000-1000-8000-00805f9b34fb",
    "0000ffe1-0000-1000-8000-00805f9b34fb",
    "00002af1-0000-1000-8000-00805f9b34fb",
    "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
]
BLE_CHUNK = 20          # bytes per write: fits the smallest BLE packet


def _ble_gatt_attr(transcript, mac, preferred_uuids, env_var):
    """Pick the D-Bus characteristic path (or UUID fallback) for mac from
    bluetoothctl's GATT discovery output."""
    custom = (bmwcam.env(env_var, "") or "").strip().lower()
    preferred = ([custom] if custom else []) + [u for u in preferred_uuids if u != custom]
    dev_tag = re.escape("dev_" + mac.upper().replace(":", "_"))
    found = [(m[1], m[2].lower()) for m in re.finditer(
        rf"(/\S+/{dev_tag}/service[0-9a-f]+/char[0-9a-f]+)\s+([0-9a-f-]{{36}})",
        transcript, re.I)]
    for want in preferred:
        for path, uuid in found:
            if uuid == want:
                return path
    if found:
        std_svcs = {
            m[1].lower() for m in re.finditer(
                rf"(/\S+/{dev_tag}/service[0-9a-f]+)\s+([0-9a-f-]{{36}})",
                transcript, re.I)
            if m[2].lower() in STANDARD_SERVICES
        }
        for path, _ in found:
            if path.rsplit("/", 1)[0].lower() not in std_svcs:
                return path
    return preferred[0]


class BlePaused(OSError):
    """Connection attempt aborted so pairing (or shutdown) can use the adapter."""


def import_bleak():
    """The bleak module, or None if it isn't installed."""
    try:
        import bleak
        return bleak
    except ImportError:
        return None


def pick_characteristics(services, write_uuid=None, notify_uuid=None):
    """(write characteristic, notify characteristic, write with response?)
    for the dongle's serial data. BMW_OBD_BLE_WRITE / BMW_OBD_BLE_NOTIFY
    (or the arguments) name them; otherwise the service that has both a
    writable and a notifying characteristic is used, preferring the ones
    OBD dongles usually have."""
    write_uuid = (write_uuid or bmwcam.env("BMW_OBD_BLE_WRITE", "") or "").lower()
    notify_uuid = (notify_uuid or bmwcam.env("BMW_OBD_BLE_NOTIFY", "") or "").lower()
    chars = [(s, c) for s in services for c in s.characteristics]

    def props(c):
        return {p.lower() for p in (c.properties or [])}

    def can_write(c):
        return bool(props(c) & {"write", "write-without-response"})

    def can_notify(c):
        return bool(props(c) & {"notify", "indicate"})

    write = notify = None
    if write_uuid or notify_uuid:
        write = next((c for _, c in chars if c.uuid.lower() == write_uuid), None) if write_uuid else None
        notify = next((c for _, c in chars if c.uuid.lower() == notify_uuid), None) if notify_uuid else None
        if write_uuid and write is None:
            raise OSError(f"the dongle has no characteristic {write_uuid} (BMW_OBD_BLE_WRITE)")
        if notify_uuid and notify is None:
            raise OSError(f"the dongle has no characteristic {notify_uuid} (BMW_OBD_BLE_NOTIFY)")
    candidates = []
    for s in services:
        if s.uuid.lower() in STANDARD_SERVICES:
            continue
        w = next((c for c in s.characteristics if can_write(c)), None)
        n = next((c for c in s.characteristics if can_notify(c)), None)
        if w and n:
            rank = KNOWN_SERVICES.index(s.uuid.lower()) if s.uuid.lower() in KNOWN_SERVICES else len(KNOWN_SERVICES)
            candidates.append((rank, w, n))
    candidates.sort(key=lambda x: x[0])
    if candidates:
        write = write or candidates[0][1]
        notify = notify or candidates[0][2]
    if write is None or notify is None:
        found = ", ".join(f"{c.uuid} ({'/'.join(sorted(props(c)))})" for _, c in chars) or "none"
        raise OSError("couldn't find the dongle's data characteristics; set BMW_OBD_BLE_WRITE and "
                      f"BMW_OBD_BLE_NOTIFY. Characteristics: {found}")
    # write-without-response is faster and what these dongles expect, when offered
    response = "write-without-response" not in props(write)
    return write, notify, response


def ble_error(address, e):
    """An OSError saying what a failed BLE connection most likely means."""
    msg = str(e) or e.__class__.__name__
    if isinstance(e, (TimeoutError, concurrent.futures.TimeoutError, asyncio.TimeoutError)):
        return OSError(f"BLE connection to {address} timed out: the dongle is asleep, out of "
                       "range, or connected to another device (a phone app?)")
    if "was not found" in msg:
        return OSError(f"BLE dongle {address} wasn't found: it's asleep (ignition off?), out of "
                       "range, or connected to another device (a phone app?)")
    if AUTH_ERRORS.search(msg) or re.search(r"NotAuthorized|encrypt", msg, re.I):
        return OSError(f"BLE connection to {address} failed: {msg}. The dongle wants pairing: "
                       "use Pair (an OBDLink CX accepts it only in the first 5 minutes after "
                       "power-on; unplug it, plug it back in and pair with passkey 123456)")
    # When a BLE dongle like the OBDLink CX drops an unencrypted or stale-bonded
    # connection during StartNotify/Connect, bleak's BlueZ D-Bus backend closes
    # its method-call bus on the disconnect signal and aborts in-flight calls
    # with EOFError (or "failed to discover services, device disconnected").
    if isinstance(e, EOFError) or msg == "EOFError" or "device disconnected" in msg.lower():
        return OSError(f"BLE connection to {address} dropped during setup ({msg}). "
                       "The dongle likely refused an unpaired or stale bond: use Pair "
                       "(an OBDLink CX accepts pairing only in the first 5 minutes after "
                       "power-on; unplug it, plug it back in and pair with passkey 123456)")
    if isinstance(e, OSError) and not msg.startswith("BLE"):
        return OSError(f"BLE connection to {address} failed: {msg}")
    if isinstance(e, OSError):
        return e
    return OSError(f"BLE connection to {address} failed: {msg}")


def bt_disconnect_stale(address):
    """If bluetoothd itself holds an open connection to address, disconnect it
    so a single-connection BLE dongle resumes advertising for bleak."""
    if not shutil.which("bluetoothctl"):
        return False
    code, info = bluetoothctl("info", address, timeout=4)
    if code != 0 or not re.search(r"^\s*Connected:\s*yes\b", info, re.I | re.M):
        return False
    bluetoothctl("disconnect", address, timeout=5)
    detail(f"disconnected stale BlueZ link to {address}")
    return True


class BleTransport:
    """The Transport interface over a BLE dongle: commands are written to one
    GATT characteristic and the answers arrive as notifications on another.
    bleak is asyncio-based, so it runs in an event loop on its own thread."""

    def __init__(self, address, timeout=20.0, abort_if=None):
        bleak = import_bleak()
        if bleak is None:
            raise OSError("Bluetooth LE dongles need the bleak Python module "
                          "(apt-get install python3-bleak)")
        self.address = address
        self.abort_if = abort_if
        self.buf = bytearray()
        self.cond = threading.Condition()
        self.closed = False
        self.client = None
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="bmwobd-ble", daemon=True)
        self.thread.start()
        try:
            self._run(self._connect(bleak), timeout, abort_if=abort_if)
        except BlePaused:
            self.close()
            raise
        except Exception as e:
            self.close()
            raise ble_error(address, e) from e

    def _run(self, coro, timeout, abort_if=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        deadline = time.monotonic() + timeout
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise concurrent.futures.TimeoutError()
                if abort_if and abort_if():
                    raise BlePaused("paused for pairing")
                try:
                    return fut.result(min(0.5, left))
                except concurrent.futures.TimeoutError:
                    continue
        except BaseException:
            # stop the attempt and let BleakClient's cancellation handler send
            # Disconnect to bluetoothd before close() stops the event loop, or
            # bluetoothd stays busy connecting and the next try fails with "InProgress"
            fut.cancel()
            try:
                fut.result(3)
            except BaseException:
                pass
            raise

    async def _connect(self, bleak):
        for attempt in (0, 1):
            self.closed = False
            client = bleak.BleakClient(self.address, disconnected_callback=self._on_disconnect)
            self.client = client
            try:
                await client.connect()
                services = getattr(client, "services", None)
                if not services:
                    services = await client.get_services()     # bleak < 0.20
                self.write_char, self.notify_char, self.response = pick_characteristics(list(services))
                await client.start_notify(self.notify_char, self._on_notify)
                break
            except Exception as e:
                msg = str(e) or e.__class__.__name__
                if attempt == 0 and "was not found" in msg and bt_disconnect_stale(self.address):
                    await asyncio.sleep(0.5)
                    continue
                if attempt == 0 and (isinstance(e, EOFError) or "le-connection-abort" in msg
                                     or "InProgress" in msg):
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    await asyncio.sleep(1.0)
                    continue
                raise
        detail(f"BLE {self.address}: writing to {self.write_char.uuid if hasattr(self.write_char, 'uuid') else self.write_char}, "
               f"answers from {self.notify_char.uuid if hasattr(self.notify_char, 'uuid') else self.notify_char}")

    def _on_notify(self, _sender, data):
        with self.cond:
            self.buf += bytes(data)
            self.cond.notify_all()

    def _on_disconnect(self, _client):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def write(self, data):
        if self.closed:
            raise ConnectionError("dongle disconnected")
        for i in range(0, len(data), BLE_CHUNK):
            try:
                self._run(self.client.write_gatt_char(self.write_char, bytes(data[i:i + BLE_CHUNK]),
                                                      response=self.response), 10)
            except Exception as e:
                raise ConnectionError(f"BLE write failed: {e or e.__class__.__name__}") from e

    def read(self, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.buf or self.closed, max(0.0, timeout))
            if self.buf:
                data = bytes(self.buf)
                self.buf.clear()
                return data
            if self.closed:
                raise ConnectionError("dongle disconnected")
            return b""

    def drain(self):
        with self.cond:
            self.buf.clear()

    def close(self):
        if self.client is not None:
            try:
                self._run(self.client.disconnect(), 5)
            except Exception:
                pass
            self.client = None
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)
        if not self.loop.is_running():
            self.loop.close()


def ble_scan(seconds=6):
    """Nearby BLE devices [{address, name}] (empty without bleak)."""
    bleak = import_bleak()
    if bleak is None:
        return []
    for attempt in (0, 1):
        try:
            found = asyncio.run(asyncio.wait_for(bleak.BleakScanner.discover(timeout=seconds),
                                                 seconds + 10))
            return [{"address": d.address.upper(), "name": d.name or ""} for d in found]
        except Exception as e:
            if attempt == 0 and "InProgress" in str(e):
                time.sleep(0.5)
                continue
            detail(f"BLE scan failed: {e or e.__class__.__name__}")
            return []
    return []


class ObdError(Exception):
    pass


class ELM327:
    """The ELM327 command protocol: text commands ending in CR, answered by
    text lines and a '>' prompt."""

    def __init__(self, transport, timeout=2.0):
        self.t = transport
        self.timeout = timeout
        self.version = None
        self.protocol = None
        self.count_suffix = True     # "010D1": return after the first answer (ELM327 v1.3+)
        self.supported = set()       # PIDs the car answers

    def command(self, cmd, timeout=None):
        """Send cmd and return the answer's lines, without echo and prompt."""
        self.t.drain()
        self.t.write(cmd.encode("ascii") + b"\r")
        deadline = time.monotonic() + (timeout or self.timeout)
        buf = b""
        while b">" not in buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ObdError(f"no answer to {cmd} within {timeout or self.timeout:.0f}s")
            buf += self.t.read(left)
        text = buf.split(b">")[0].decode("ascii", "replace")
        lines = []
        for line in re.split(r"[\r\n]+", text):
            line = line.strip()
            if not line or line.replace(" ", "") == cmd.replace(" ", ""):
                continue
            if line.startswith("SEARCHING"):
                continue
            lines.append(line)
        return lines

    def init(self):
        lines = self.command("ATZ", timeout=5)
        self.version = next((l for l in lines if "ELM" in l.upper()), lines[-1] if lines else "?")
        for cmd in ("ATE0", "ATL0", "ATS0", "ATH0", "ATAT1", "ATSP0"):
            self.command(cmd)
        # the first request makes it search for the car's protocol
        self.supported = set()
        base = 0x00
        while True:
            ans = self._request(base, 4, timeout=12 if base == 0 else 4)
            if ans is None:
                if base == 0:
                    raise ObdError("the car doesn't answer OBD requests (ignition off?)")
                break
            bits = int.from_bytes(ans, "big")
            for i in range(32):
                if bits & (1 << (31 - i)):
                    self.supported.add(base + i + 1)
            if base + 0x20 not in self.supported or base >= 0xC0:
                break
            base += 0x20
        try:
            self.protocol = " ".join(self.command("ATDP")) or None
        except ObdError:
            self.protocol = None

    @staticmethod
    def _answers(lines):
        """The hex of each answer in lines. Answers longer than one CAN frame
        come split over lines, after their length: '008', '0:419A07001800',
        '1:7B000000000000'; those are joined."""
        out, cur = [], None
        for line in lines:
            h = re.sub(r"[^0-9A-F:]", "", line.upper())
            m = re.fullmatch(r"([0-9A-F]):([0-9A-F]*)", h)
            if m:
                if m[1] == "0":
                    if cur:
                        out.append(cur)
                    cur = ""
                if cur is not None:
                    cur += m[2]
                continue
            if cur:
                out.append(cur)
            cur = None
            if not re.fullmatch(r"[0-9A-F]{3}", h):     # not a length line
                out.append(h.replace(":", ""))
        if cur:
            out.append(cur)
        return out

    def _request(self, pid, nbytes, timeout=None):
        """Raw mode 01 request: the data bytes, or None for NO DATA."""
        want = f"41{pid:02X}"
        for attempt in (0, 1):
            cmd = f"01{pid:02X}" + ("1" if self.count_suffix else "")
            lines = self.command(cmd, timeout)
            joined = " ".join(lines).upper()
            if self.count_suffix and lines and all(l.strip() == "?" for l in lines):
                self.count_suffix = False     # an older clone that doesn't know the suffix
                continue
            for h in self._answers(lines):
                i = h.find(want)
                if i >= 0 and len(h) >= i + 4 + 2 * nbytes:
                    return bytes.fromhex(h[i + 4:i + 4 + 2 * nbytes])
            if "NO DATA" in joined or not joined:
                return None
            for err in ("UNABLE TO CONNECT", "CAN ERROR", "BUS ERROR", "BUS INIT", "STOPPED",
                        "LV RESET", "ERR"):
                if err in joined:
                    raise ObdError(f"{cmd}: {joined.strip()}")
            return None
        return None

    def read(self, field, cache=None):
        """field's value, or None. cache ({pid: data}) saves asking again for
        a PID another field already read this round."""
        if cache is not None and field.pid in cache:
            data = cache[field.pid]
        else:
            data = self._request(field.pid, field.nbytes)
            if cache is not None:
                cache[field.pid] = data
        if data is None:
            return None
        return field.decode(data)


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------

def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip().replace("-", "")[:12]
    except OSError:
        return "noboot" + str(int(time.time()))


def boottime():
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


class SampleWriter:
    """Appends samples to <dir>/obd_<boot>_<boottime>.jsonl, one JSON object
    per line: {"m": boottime, "t": wall clock, "v": {field: value}}. The
    first line of a file is a header ({"boot": ..., "fields": [...]})."""

    def __init__(self, directory, boot=None, keep_days=None, max_mb=None):
        self.dir = directory
        self.boot = boot or boot_id()
        self.f = None
        self.opened = 0.0
        self.last_sync = 0.0
        self.keep_days = keep_days
        self.max_mb = max_mb
        self.lines = 0

    def path(self):
        return self.f.name if self.f else None

    def _open(self, fields):
        self.close()
        os.makedirs(self.dir, exist_ok=True)
        m = boottime()
        name = f"obd_{self.boot}_{int(m):08d}.jsonl"
        self.f = open(os.path.join(self.dir, name), "a")
        self.opened = m
        self.f.write(json.dumps({"boot": self.boot, "m": round(m, 3), "t": round(time.time(), 3),
                                 "fields": fields}) + "\n")
        self.f.flush()
        prune_logs(self.dir, self.keep_days, self.max_mb, keep=self.f.name)

    def write(self, values, fields):
        m = boottime()
        if self.f is None or m - self.opened >= FILE_SECONDS:
            self._open(fields)
        self.f.write(json.dumps({"m": round(m, 3), "t": round(time.time(), 3), "v": values},
                                separators=(",", ":")) + "\n")
        self.f.flush()
        self.lines += 1
        if m - self.last_sync >= 10:
            # the board loses power when the car is switched off
            self.last_sync = m
            try:
                os.fsync(self.f.fileno())
            except OSError:
                pass

    def close(self):
        if self.f:
            try:
                self.f.flush()
                os.fsync(self.f.fileno())
            except OSError:
                pass
            self.f.close()
            self.f = None


def env_float(name, default, minimum=None):
    """A number from the environment, or default if it's unset or not a
    number (a typo in the config shouldn't stop the logger)."""
    raw = bmwcam.env(name, "")
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        detail(f"ignoring {name}={raw!r} (not a number), using {default}")
        value = float(default)
    if value != value or value in (float("inf"), float("-inf")):     # nan/inf
        value = float(default)
    return value if minimum is None else max(minimum, value)


def prune_logs(directory, keep_days=None, max_mb=None, keep=None):
    """Delete log files older than BMW_OBD_KEEP_DAYS (default 30), then the
    oldest ones until the rest fit in BMW_OBD_MAX_MB (default 500)."""
    if keep_days is None:
        keep_days = env_float("BMW_OBD_KEEP_DAYS", 30, minimum=0)
    if max_mb is None:
        max_mb = env_float("BMW_OBD_MAX_MB", 500, minimum=0)
    try:
        names = [n for n in os.listdir(directory) if n.startswith("obd_") and n.endswith(".jsonl")]
    except OSError:
        return
    files = []
    for n in names:
        p = os.path.join(directory, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, p))
    files.sort()
    now = time.time()
    total = sum(size for _, size, _ in files)
    for mtime, size, p in files:
        if p == keep:
            continue
        if (keep_days > 0 and now - mtime > keep_days * 86400) or \
                (max_mb > 0 and total > max_mb * 1e6):
            try:
                os.unlink(p)
                total -= size
            except OSError:
                pass
    # chart summaries (summary_path()) of logs that are gone
    for n in names_or_empty(directory):
        if n.startswith("obd_") and n.endswith(SUMMARY_SUFFIX) and \
                not os.path.exists(os.path.join(directory, n[:-len(SUMMARY_SUFFIX)] + ".jsonl")):
            try:
                os.unlink(os.path.join(directory, n))
            except OSError:
                pass


def names_or_empty(directory):
    try:
        return os.listdir(directory)
    except OSError:
        return []


def _first_lines(path, n=2):
    out = []
    with open(path) as f:
        for line in f:
            out.append(line)
            if len(out) >= n:
                break
    return out


def _last_json_line(path):
    """The last complete JSON line (the very last may be cut by a power loss)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 8192))
        tail = f.read()
    for line in reversed(tail.split(b"\n")):
        try:
            d = json.loads(line)
            if isinstance(d, dict) and "m" in d and "t" in d:
                return d
        except ValueError:
            continue
    return None


class TelemetryLog:
    """Reads the sample log, placing each sample at the right wall-clock time.

    Within one boot CLOCK_BOOTTIME is reliable but the wall clock may jump
    (bmwlive.py sets it from the car's first recording). A sample's time is
    its boottime plus the boot's newest (wall clock - boottime) offset."""

    def __init__(self, directory=None, newer_than=None):
        self.dir = directory or log_dir()
        self.files = []         # dicts: path, boot, first_m, last_m, last_t, mtime
        self.offsets = {}       # boot -> wall - boottime
        self._parsed = {}       # path -> [(m, values)]
        self._scan(newer_than)

    def _scan(self, newer_than=None):
        try:
            names = sorted(n for n in os.listdir(self.dir)
                           if n.startswith("obd_") and n.endswith(".jsonl"))
        except OSError:
            return
        newest = {}
        for n in names:
            p = os.path.join(self.dir, n)
            try:
                mtime = os.stat(p).st_mtime
                if newer_than is not None and mtime < newer_than - 60:
                    continue        # last written before the time asked about
                head = [json.loads(l) for l in _first_lines(p, 2)]
                last = _last_json_line(p)
            except (OSError, ValueError):
                continue
            if not head or "boot" not in head[0] or last is None:
                continue
            first = head[1] if len(head) > 1 else last
            info = {"path": p, "boot": head[0]["boot"], "first_m": first["m"],
                    "last_m": last["m"], "last_t": last["t"], "mtime": mtime}
            self.files.append(info)
            cur = newest.get(info["boot"])
            if cur is None or info["last_m"] > cur["last_m"]:
                newest[info["boot"]] = info
        self.offsets = {b: i["last_t"] - i["last_m"] for b, i in newest.items()}

    def _samples(self, path):
        if path not in self._parsed:
            rows = []
            try:
                with open(path) as f:
                    for line in f:
                        try:
                            d = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(d, dict) and "v" in d and "m" in d:
                            rows.append((d["m"], d["v"]))
            except OSError:
                pass
            self._parsed[path] = rows
        return self._parsed[path]

    def files_between(self, start, end):
        """[(file info, offset)] of the files with samples between start and end."""
        out = []
        for info in self.files:
            off = self.offsets.get(info["boot"])
            if off is None:
                continue
            if info["last_m"] + off < start or info["first_m"] + off > end:
                continue
            out.append((info, off))
        return out

    def samples(self, start, end):
        """[(epoch, {field: value})] between start and end (epoch seconds)."""
        out = []
        for info, off in self.files_between(start, end):
            for m, values in self._samples(info["path"]):
                t = m + off
                if start <= t <= end:
                    out.append((t, values))
        out.sort(key=lambda r: r[0])
        return out


# ---------------------------------------------------------------------------
# Charts (the web UI's OBD tab)
# ---------------------------------------------------------------------------

LIVE_SECONDS = 600          # what the Live view shows
MAX_POINTS = 720            # default most points a history answer has
SUMMARY_STEP = 5            # seconds per bucket in a log file's cached summary
SUMMARY_SUFFIX = ".sum.json"
# id, title, fields, y axis: "zero" (from 0), "percent" (0-100) or "float"
# (fitted to the values). Fields not listed get a chart of their own; the
# "status" group (braking) is drawn as shading, not as a chart.
CHART_GROUPS = [
    ("speed", "Speed", ["speed"], "zero"),
    ("rpm", "Engine speed", ["rpm"], "zero"),
    ("pedals", "Pedals and load", ["accel_pedal", "throttle", "engine_load"], "percent"),
    ("temp", "Temperatures", ["coolant_temp", "oil_temp", "intake_temp", "ambient_temp"], "float"),
    ("pressure", "Pressure", ["map", "baro"], "zero"),
    ("maf", "Air flow", ["maf"], "zero"),
    ("timing", "Timing advance", ["timing_advance"], "float"),
    ("fuel_rate", "Fuel rate", ["fuel_rate"], "zero"),
    ("levels", "Fuel and charge", ["fuel_level", "hv_soc"], "percent"),
    ("voltage", "12 V battery", ["voltage"], "float"),
    ("hv_voltage", "High-voltage battery", ["hv_voltage"], "float"),
    ("hv_current", "High-voltage current", ["hv_current"], "float"),
    ("hv_power", "High-voltage power", ["hv_power"], "float"),
    ("odometer", "Odometer", ["odometer"], "float"),
    ("status", "Braking", ["braking"], None),
]


def chart_groups():
    """[(id, title, keys, axis)] covering every field."""
    groups = [(g, t, list(keys), a) for g, t, keys, a in CHART_GROUPS]
    listed = {k for _, _, keys, _ in groups for k in keys}
    groups[-1:-1] = [(f.key, f.label, [f.key], "float") for f in FIELDS if f.key not in listed]
    return groups


class Buckets:
    """Values summed into buckets of `step` seconds; each answer row is timed
    at its bucket's start, so a bucket keeps its time between refreshes."""

    def __init__(self, step):
        self.step = step
        self.rows = {}          # bucket -> {key: [sum, count]}

    def add(self, t, key, total, count):
        slot = self.rows.setdefault(int(t // self.step), {})
        cur = slot.get(key)
        if cur is None:
            slot[key] = [total, count]
        else:
            cur[0] += total
            cur[1] += count

    def add_values(self, t, values):
        for k, v in values.items():
            if isinstance(v, (int, float)) and math.isfinite(v):
                self.add(t, k, float(v), 1)

    def keys(self):
        return {k for slot in self.rows.values() for k in slot}


def _tail_rows(path, m_from):
    """[(m, values)] of a log file with m >= m_from, reading only as much of
    the end of the file as that needs (the Live view asks every second)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = 32768
            while True:
                pos = max(0, size - chunk)
                f.seek(pos)
                lines = f.read(size - pos).split(b"\n")
                if pos > 0:
                    lines = lines[1:]           # probably cut in the middle
                rows = []
                for line in lines:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and "v" in d and "m" in d:
                        rows.append((d["m"], d["v"]))
                if pos == 0 or (rows and rows[0][0] < m_from):
                    return [r for r in rows if r[0] >= m_from]
                chunk *= 4
    except OSError:
        return []


def summary_path(path):
    return path[:-len(".jsonl")] + SUMMARY_SUFFIX


def file_summary(info):
    """[[m, {key: [sum, count]}]] of one log file in SUMMARY_STEP
    buckets of boottime. Kept next to files that aren't written any more, so
    long time ranges don't parse days of samples on every refresh."""
    path = info["path"]
    cache = summary_path(path)
    try:
        if os.stat(cache).st_mtime >= info["mtime"]:
            with open(cache) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    acc = Buckets(SUMMARY_STEP)
    for m, values in _tail_rows(path, float("-inf")):
        acc.add_values(m, values)
    out = [[b * SUMMARY_STEP, slot] for b, slot in sorted(acc.rows.items())]
    if time.time() - info["mtime"] > 120:
        try:
            _write_atomic(cache, json.dumps(out, separators=(",", ":")))
        except OSError:
            pass
    return out


def chart_value(field, value, units):
    v = to_display(field, value, units) if field else value
    return round(v, 3)


def current_values(status, units):
    """The tiles at the top of the OBD tab: the daemon's newest values."""
    out = []
    values = status.get("values") or {}
    for f in FIELDS:
        if f.key not in values or not isinstance(values[f.key], (int, float)):
            continue
        out.append({"key": f.key, "label": f.label, "unit": display_unit(f, units),
                    "value": chart_value(f, values[f.key], units), "decimals": f.decimals})
    return out


def chart_query(since=None, minutes=None, points=MAX_POINTS, now=None, directory=None,
                status=None, settings=None):
    """The OBD tab's charts, in the shape boardstats.py's web answer has:
    live samples (1 s averages) newer than `since`, or the last `minutes`
    averaged down to at most `points` rows. Values are in the chosen units."""
    now = time.time() if now is None else now
    status = read_status() if status is None else status
    settings = load_settings() if settings is None else settings
    units = settings.get("units", "metric")
    if minutes is not None:
        start = now - minutes * 60
        step = max(1.0, minutes * 60 / points)
    else:
        start = max(since or 0, now - LIVE_SECONDS - 60)
        step = 1.0
    start = math.floor(start / step) * step     # the whole bucket `since` is in
    acc = Buckets(step)
    tlog = TelemetryLog(directory, newer_than=start)
    for info, off in tlog.files_between(start, now + 60):
        if step >= SUMMARY_STEP:
            for m, slot in file_summary(info):
                t = m + off + SUMMARY_STEP / 2
                if start <= t <= now + 60:
                    for k, (total, count, *_) in slot.items():
                        acc.add(t, k, total, count)
        else:
            for m, values in _tail_rows(info["path"], start - off):
                if m + off <= now + 60:
                    acc.add_values(m + off, values)

    keys = sorted(acc.keys(), key=lambda k: FIELD_ORDER.get(k, len(FIELDS)))
    columns = ["t"] + keys
    samples = []
    for b, slot in sorted(acc.rows.items()):
        row = [round(b * step, 3)]
        for k in keys:
            cur = slot.get(k)
            if cur is None:
                row.append(None)
            else:
                # braking averages to the share of the time spent braking;
                # the charts shade where it's at least half
                row.append(chart_value(FIELD_BY_KEY.get(k), cur[0] / cur[1], units))
        samples.append(row)

    groups, meta = [], {}
    for gid, title, gkeys, axis in chart_groups():
        unit = ""
        for k in gkeys:
            f = FIELD_BY_KEY[k]
            unit = unit or display_unit(f, units)
            meta[k] = {"label": f.label, "group": gid, "unit": display_unit(f, units),
                       "decimals": f.decimals}
            if f.every:
                meta[k]["gap"] = max(f.every * 2.5, 5)    # read less often: don't break the line
        groups.append({"id": gid, "title": title, "unit": unit, "axis": axis})
    state = status.get("state") or "not-running"
    return {
        "now": now,
        "interval": 1,
        "step": step if minutes is not None else 0,
        "running": state == "connected",
        "status": dict({k: status.get(k) for k in ("error", "elm", "protocol",
                                                   "queries_per_second", "device", "since")},
                       state=state),
        "current": current_values(status, units) if state == "connected" else [],
        "settings": {"enabled": settings.get("enabled"), "device": settings.get("device"),
                     "record": settings.get("record"), "units": units},
        "obd_enabled": bmwcam.env("BMW_OBD", "true") == "true",
        "groups": groups,
        "columns": columns,
        "meta": {k: meta[k] for k in keys if k in meta},
        "samples": samples,
    }


def web_chart(qs, **kw):
    """chart_query() for a query string: since=EPOCH, or minutes=N[&points=P]."""
    args = urllib.parse.parse_qs(qs or "", keep_blank_values=True, max_num_fields=5)

    def number(name, lo, hi):
        if name not in args:
            return None
        try:
            v = float(args[name][0])
        except ValueError:
            raise ValueError(f"{name} isn't a number") from None
        if not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"{name} out of range")
        return v

    unknown = set(args) - {"since", "minutes", "points"}
    if unknown:
        raise ValueError("unknown parameter " + sorted(unknown)[0])
    since = number("since", 0, 1e11)
    minutes = number("minutes", 1, 60 * 24 * 31)
    points = number("points", 10, 5000)
    return chart_query(since=since, minutes=minutes, points=int(points or MAX_POINTS), **kw)


# ---------------------------------------------------------------------------
# Sidecar files
# ---------------------------------------------------------------------------

def sidecar_paths(composite_path):
    """(telemetry json, srt) next to a ..._Composite.mp4 path."""
    base = composite_path[:-len("_Composite.mp4")] if composite_path.endswith("_Composite.mp4") \
        else os.path.splitext(composite_path)[0]
    return base + "_Telemetry.json", os.path.splitext(composite_path)[0] + ".srt"


def start_epoch(start):
    """A recording's start (naive datetime from its file name, the car's and
    so the board's local time) as epoch seconds."""
    return start.timestamp()


def build_sidecar(samples, start, duration, record, stamp=None, event_type=None):
    """The sidecar data for samples [(epoch, values)] of a recording that
    started at epoch `start`. None if there's nothing to put in it."""
    keys = [k for k in sorted(set(record), key=FIELD_ORDER.get)
            if any(k in v for _, v in samples)]
    if not keys:
        return None
    rows = []
    for t, v in samples:
        if not any(k in v for k in keys):
            continue
        rows.append([round(t - start, 2)] + [v.get(k) for k in keys])
    if not rows:
        return None
    return {
        "version": 1,
        "stamp": stamp,
        "type": event_type,
        "start": round(start, 3),
        "start_local": datetime.datetime.fromtimestamp(start).isoformat(timespec="seconds"),
        "duration": round(duration, 3) if duration else None,
        "fields": [FIELD_BY_KEY[k].describe() for k in keys],
        "columns": ["t"] + keys,
        "samples": rows,
    }


def timeline(sidecar, keys, units="metric", step=0.25, stale=STALE_SECONDS):
    """[(start, end, [texts])]: what to show when, for the fields in keys
    (that the sidecar has), on a grid of `step` seconds. A value is shown
    until a newer one arrives, for at most `stale` seconds."""
    cols = sidecar["columns"]
    keys = [k for k in keys if k in cols]
    rows = sorted(sidecar["samples"], key=lambda r: r[0])
    if not keys or not rows:
        return []
    idx = {k: cols.index(k) for k in keys}
    duration = sidecar.get("duration") or (rows[-1][0] + step)
    last = {}                   # key -> (t, value)
    events = []
    i = 0
    for j in range(int(math.ceil(duration / step))):
        t = j * step
        while i < len(rows) and rows[i][0] <= t:
            for k in keys:
                v = rows[i][idx[k]]
                if v is not None:
                    last[k] = (rows[i][0], v)
            i += 1
        texts = []
        for k in keys:
            if k in last and t - last[k][0] <= stale:
                s = format_value(FIELD_BY_KEY[k], last[k][1], units)
                if s:
                    texts.append(s)
        end = min(t + step, duration)
        if not texts or end <= t:
            continue
        if events and events[-1][2] == texts and abs(events[-1][1] - t) < 1e-6:
            events[-1] = (events[-1][0], end, texts)
        else:
            events.append((t, end, texts))
    return events


def _srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def srt_text(sidecar, keys, units="metric"):
    out = []
    for n, (s, e, texts) in enumerate(timeline(sidecar, keys, units), 1):
        out.append(f"{n}\n{_srt_time(s)} --> {_srt_time(e)}\n{'  '.join(texts)}\n")
    return "\n".join(out)


def _ass_time(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_text(sidecar, keys, width, height, units="metric", position="bottom-left"):
    """An ASS subtitle script drawing the chosen values over a width x height
    video, or None if there's nothing to draw."""
    events = timeline(sidecar, keys, units)
    if not events:
        return None
    size = max(14, round(height / 26))
    margin = max(8, round(height / 60))
    align = POSITIONS.get(position, 1)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: OBD,DejaVu Sans Mono,{size},&H00FFFFFF,&H00FFFFFF,&H70000000,&H70000000,"
        f"1,0,0,0,100,100,0,0,3,{max(2, size // 5)},0,{align},{margin},{margin},{margin},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for s, e, texts in events:
        parts = []
        for t in texts:
            t = t.replace("\\", "/").replace("{", "(").replace("}", ")")
            parts.append("{\\c&H3030FF&}" + t + "{\\c}" if t == "BRAKE" else t)
        lines.append(f"Dialogue: 0,{_ass_time(s)},{_ass_time(e)},OBD,,0,0,0,,{'   '.join(parts)}")
    return "\n".join(lines) + "\n"


def _write_atomic(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_sidecars(composite_path, clipset, duration, settings=None, tlog=None, force=False):
    """Write the telemetry sidecar (and .srt) for a recording's composite
    path. Returns the sidecar data, or None if there's no telemetry for the
    recording.

    An existing _Telemetry.json is kept as it is (unless force): it holds what
    was recorded at the time, and the raw log it came from may be gone by now.
    The .srt is derived from it, so it's brought in line with the current
    settings: removed if subtitles are off, rewritten if the units changed."""
    json_path, srt_path = sidecar_paths(composite_path)
    settings = settings or load_settings()
    if not force and os.path.exists(json_path):
        try:
            with open(json_path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = None
        if data is not None:
            sync_srt(data, srt_path, settings)
            return data
    if not settings["record"]:
        return None
    start = start_epoch(clipset.start)
    duration = duration or 0
    tlog = tlog or TelemetryLog()
    samples = tlog.samples(start - 1, start + max(duration, 1) + 1)
    data = build_sidecar(samples, start, duration, settings["record"],
                         clipset.stamp, clipset.event_type)
    if data is None:
        return None
    _write_atomic(json_path, json.dumps(data, separators=(",", ":")) + "\n")
    sync_srt(data, srt_path, settings)
    bmwcam.detail(f"{clipset}: telemetry sidecar with {len(data['samples'])} sample(s) of "
                  f"{', '.join(c for c in data['columns'][1:])} -> {os.path.basename(json_path)}")
    return data


def sync_srt(data, srt_path, settings):
    """Make the .srt next to a sidecar match the settings: written (only if
    its content changed) when subtitles are on, removed when they're off."""
    text = None
    if settings.get("srt", True):
        try:
            text = srt_text(data, [f["key"] for f in data.get("fields", [])], settings["units"])
        except (KeyError, TypeError, ValueError) as e:
            detail(f"can't make subtitles from {os.path.basename(srt_path)}: {e}")
            return
    if text:
        try:
            with open(srt_path) as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        _write_atomic(srt_path, text)
    else:
        try:
            os.unlink(srt_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            detail(f"couldn't remove {srt_path}: {e}")


def burnin_keys(settings=None):
    settings = settings or load_settings()
    return [k for k in settings["burnin"] if k in settings["record"]]


def burnin_ass(sidecar, path, width, height, settings=None):
    """Write the ASS file for burning in the chosen values. Returns the keys
    drawn, or [] if there's nothing to draw (no burn-in chosen, or no data)."""
    settings = settings or load_settings()
    keys = [k for k in burnin_keys(settings) if sidecar and k in sidecar["columns"]]
    if not keys:
        return []
    text = ass_text(sidecar, keys, width, height, settings["units"], settings["burnin_position"])
    if not text:
        return []
    _write_atomic(path, text)
    return keys


# ---------------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------------

def brake_decel():
    return env_float("BMW_OBD_BRAKE_DECEL", 5)


class BrakeEstimator:
    """Braking = slowing faster than BMW_OBD_BRAKE_DECEL km/h/s with the
    accelerator released (if the pedal is read)."""

    def __init__(self):
        self.prev = None        # (t, speed)
        self.pedal_rest = None  # lowest pedal reading seen (the resting position)
        self.limit = brake_decel()

    def update(self, t, values):
        pedal = values.get("accel_pedal")
        if pedal is not None:
            self.pedal_rest = pedal if self.pedal_rest is None else min(self.pedal_rest, pedal)
        speed = values.get("speed")
        if speed is None:
            return None
        result = None
        if self.prev is not None and 0.05 < t - self.prev[0] < 3:
            decel = (self.prev[1] - speed) / (t - self.prev[0])
            released = pedal is None or self.pedal_rest is None or pedal <= self.pedal_rest + 3
            result = 1 if decel >= self.limit and released and speed > 0 else 0
        self.prev = (t, speed)
        return result


class Daemon:
    def __init__(self, args):
        self.args = args
        self.cfg_path = config_path()
        self.settings = load_settings(self.cfg_path)
        self.cfg_mtime = self._mtime()
        self.writer = SampleWriter(log_dir())
        self.stopping = False
        self.status = {"state": "starting", "since": time.time()}
        self.last_status = 0.0
        self.last_read = {}         # key -> monotonic time of the last attempt
        self.values = {}            # key -> latest value
        self.values_t = {}
        self.queries = 0
        self.rate_t0 = time.monotonic()
        self.unsupported_logged = set()

    def _mtime(self):
        try:
            return os.stat(self.cfg_path).st_mtime_ns
        except OSError:
            return None

    def settings_changed(self):
        m = self._mtime()
        if m != self.cfg_mtime:
            self.cfg_mtime = m
            new = load_settings(self.cfg_path)
            changed = new != self.settings
            self.settings = new
            return changed
        return False

    def set_status(self, state, force=False, **extra):
        self.status.update(extra)
        if self.status.get("state") != state:
            self.status["state"] = state
            self.status["since"] = time.time()
        now = time.monotonic()
        if not force and now - self.last_status < STATUS_SECONDS:
            return
        self.last_status = now
        dt = now - self.rate_t0
        self.status.update(
            device=self.settings["device"], enabled=self.settings["enabled"],
            values={k: v for k, v in self.values.items()
                    if time.monotonic() - self.values_t.get(k, 0) < 30},
            queries_per_second=round(self.queries / dt, 1) if dt > 0 else None,
            samples=self.writer.lines, log_file=self.writer.path(), updated=time.time(),
            pid=os.getpid())
        if dt > 10:
            self.queries = 0
            self.rate_t0 = now
        try:
            _write_atomic(status_path(), json.dumps(self.status))
        except OSError:
            pass

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(min(0.5, end - time.monotonic()))
            if self.settings_changed() or daemon_paused():
                return

    def wanted(self):
        """Fields to read: the recorded ones, and what derived ones need."""
        keys = set(self.settings["record"])
        for k in list(keys):
            keys.update(FIELD_BY_KEY[k].needs)
        return [FIELD_BY_KEY[k] for k in sorted(keys, key=FIELD_ORDER.get)]

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stopping", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "stopping", True))
        log(f"started; settings in {self.cfg_path}, log in {self.writer.dir}")
        backoff = 5
        try:
            while not self.stopping:
                self.settings_changed()
                if not self.settings["enabled"]:
                    self.set_status("disabled", force=True, error=None)
                    self.sleep(5)
                    continue
                if not self.settings["device"]:
                    self.set_status("no-device", force=True, error=None)
                    self.sleep(5)
                    continue
                if not self.settings["record"]:
                    self.set_status("nothing-to-record", force=True, error=None)
                    self.sleep(5)
                    continue
                if daemon_paused():
                    self.set_status("paused", force=True, error=None)
                    self.sleep(1)
                    continue
                try:
                    self.session()
                    backoff = 5
                except BlePaused:
                    continue
                except (OSError, ObdError, ConnectionError) as e:
                    if self.stopping or daemon_paused():
                        continue
                    msg = str(e) or e.__class__.__name__
                    if self.status.get("error") != msg:
                        log(f"{self.settings['device']}: {msg}; retrying")
                    self.set_status("error", force=True, error=msg)
                    self.sleep(backoff)
                    backoff = min(60, backoff * 2)
        finally:
            self.writer.close()
            self.set_status("stopped", force=True)
            log("stopped")
        return 0

    def session(self):
        dev = self.settings["device"]
        kind = parse_device(dev)[0]
        self.set_status("connecting", force=True, error=None)
        if kind in ("bt", "ble"):
            bt_power_on()
        t = open_transport(dev, abort_if=lambda: self.stopping or daemon_paused())
        try:
            elm = ELM327(t)
            elm.init()
            log(f"connected to {dev}: {elm.version}, protocol {elm.protocol or '?'}, "
                f"{len(elm.supported)} PIDs supported")
            self.set_status("connected", force=True, error=None, elm=elm.version,
                            protocol=elm.protocol,
                            supported=[f.key for f in FIELDS
                                       if is_supported(f, elm.supported)],
                            connected_at=time.time())
            self.poll_loop(elm, dev)
        finally:
            t.close()

    def poll_loop(self, elm, device):
        brake = BrakeEstimator()
        no_data_since = None
        interval = env_float("BMW_OBD_INTERVAL", 0.1, minimum=0.0)
        round_start = 0.0
        while not self.stopping:
            wait = round_start + interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            round_start = time.monotonic()
            if self.settings_changed():
                log("settings changed")
                if self.settings["device"] != device or not self.settings["enabled"] \
                        or not self.settings["record"]:
                    return      # reconnect (or stop) with the new settings
            fields = self.wanted()
            recorded = set(self.settings["record"])
            now = time.monotonic()
            values = {}
            cache = {}
            for f in fields:
                if f.pid is None:
                    continue
                if f.pid not in elm.supported:
                    if f.key not in self.unsupported_logged:
                        self.unsupported_logged.add(f.key)
                        detail(f"the car doesn't report {f.label} (PID 01{f.pid:02X})")
                    continue
                if f.every and now - self.last_read.get(f.key, -1e9) < f.every:
                    continue
                self.last_read[f.key] = now
                if f.pid not in cache:
                    self.queries += 1
                v = elm.read(f, cache)
                if v is not None:
                    values[f.key] = round(v, 3)
            for f in fields:
                if f.compute and f.key in recorded and all(k in values for k in f.needs):
                    values[f.key] = round(f.compute(values), 3)
            t = time.monotonic()
            if "braking" in recorded:
                b = brake.update(t, values)
                if b is not None:
                    values["braking"] = b
            for k, v in values.items():
                self.values[k] = v
                self.values_t[k] = t
            logged = {k: v for k, v in values.items() if k in recorded}
            if logged:
                self.writer.write(logged, sorted(recorded, key=FIELD_ORDER.get))
                no_data_since = None
            else:
                no_data_since = no_data_since or t
                if t - no_data_since > 30:
                    raise ObdError("no data from the car for 30 s (ignition off?)")
                time.sleep(0.5)
            self.set_status("connected")


# ---------------------------------------------------------------------------
# Bluetooth helpers (bluetoothctl)
# ---------------------------------------------------------------------------

OBD_NAME_RE = re.compile(r"obd|elm|vgate|v-link|vlink|icar|konnwei|veepeak|carista|scan", re.I)
BLE_NAME_RE = re.compile(r"obdlink\s*cx|\bble\b", re.I)


BT_SYSFS = "/sys/class/bluetooth"
RFKILL_SYSFS = "/sys/class/rfkill"
BT_STATE = "/var/lib/bluetooth"
BT_DAEMON_WAIT = "Waiting to connect to bluetoothd"
NO_CONTROLLER = "No default controller available"


class BluetoothUnavailable(OSError):
    """Bluetooth can't be used; the message says why and what to check."""


def bluetoothctl(*args, timeout=10):
    """Run one bluetoothctl command: (exit code, output). An exit code of
    None means it timed out; bluetoothctl waits forever when bluetoothd
    isn't running, so the timeout is what ends it then."""
    try:
        r = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
        return None, out.decode("utf-8", "replace") if isinstance(out, bytes) else out


def bt_adapters(root=None):
    """The kernel's Bluetooth adapters (hci0, ...)."""
    try:
        return sorted(n for n in os.listdir(root or BT_SYSFS) if re.fullmatch(r"hci\d+", n))
    except OSError:
        return []


def bt_rfkill(root=None):
    """[(switch directory, soft blocked, hard blocked)] for Bluetooth."""
    root = root or RFKILL_SYSFS
    switches = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return switches
    for n in names:
        d = os.path.join(root, n)
        try:
            with open(os.path.join(d, "type")) as f:
                if f.read().strip() != "bluetooth":
                    continue
            flags = []
            for flag in ("soft", "hard"):
                with open(os.path.join(d, flag)) as f:
                    flags.append(f.read().strip() == "1")
        except OSError:
            continue
        switches.append((d, *flags))
    return switches


def bt_state_dir():
    """bluetoothd won't start without its state directory. If it's a link
    into /mutable (older setups) whose target is missing, create the target."""
    try:
        if os.path.islink(BT_STATE) and not os.path.exists(BT_STATE):
            os.makedirs(os.path.realpath(BT_STATE), mode=0o700, exist_ok=True)
            detail(f"created {os.path.realpath(BT_STATE)} for bluetoothd")
    except OSError as e:
        detail(f"couldn't create bluetoothd's state directory: {e}")


def bt_service_status():
    """A few lines on why bluetooth.service isn't running, for error messages."""
    try:
        r = subprocess.run(["systemctl", "status", "bluetooth", "--no-pager", "--lines", "4"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    keep = [ln for ln in lines if ln.startswith(("Active:", "Process:", "Main PID:"))] + lines[-4:]
    return "\n".join(dict.fromkeys(keep))


def bt_ready():
    """Check that Bluetooth can scan and pair, fixing what can be fixed
    (a soft rfkill block, a stopped bluetoothd, a powered-off adapter).
    Returns the adapter names; raises BluetoothUnavailable saying what's wrong."""
    if not shutil.which("bluetoothctl"):
        raise BluetoothUnavailable("Bluetooth tools aren't installed (bluetoothctl is missing; "
                                   "install the bluez package)")
    for d, soft, hard in bt_rfkill():
        if hard:
            raise BluetoothUnavailable(f"Bluetooth is turned off by a hardware switch ({d} hard block)")
        if soft:
            try:
                with open(os.path.join(d, "soft"), "w") as f:
                    f.write("0")
                detail(f"unblocked Bluetooth ({d})")
            except OSError as e:
                raise BluetoothUnavailable(f"Bluetooth is blocked by rfkill and unblocking failed: {e}")
    adapters = bt_adapters()
    if not adapters:
        raise BluetoothUnavailable(
            "The board has no Bluetooth adapter: the kernel lists none in /sys/class/bluetooth. "
            "The Bluetooth chip may need a driver, firmware or a loader service "
            "(on some boards it shares the Wi-Fi chip and is attached over a serial port).")
    code, out = bluetoothctl("show", timeout=6)
    if code is None or BT_DAEMON_WAIT in out:
        # bluetoothd isn't answering: start it once and ask again
        bt_state_dir()
        for cmd in (["systemctl", "reset-failed", "bluetooth"], ["systemctl", "start", "bluetooth"]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass
        code, out = bluetoothctl("show", timeout=6)
        if code is None or BT_DAEMON_WAIT in out:
            why = bt_service_status()
            hint = ""
            if "STATE_DIRECTORY" in why or os.path.islink(BT_STATE):
                hint = (f"\n{BT_STATE} has to be a directory (setup bind-mounts it from /mutable); "
                        "re-run setup to fix it.")
            raise BluetoothUnavailable("The Bluetooth service (bluetoothd) isn't running"
                                       + (f":\n{why}" if why else "; check 'systemctl status bluetooth'")
                                       + hint)
    if NO_CONTROLLER in out:
        raise BluetoothUnavailable(
            f"bluetoothd doesn't see the adapter ({', '.join(adapters)}); "
            "try 'systemctl restart bluetooth' or check 'btmgmt info'")
    if re.search(r"Powered:\s*no", out):
        code, out = bluetoothctl("power", "on", timeout=10)
        if code != 0 and "succeeded" not in out:
            raise BluetoothUnavailable(f"Couldn't turn the Bluetooth adapter on: {out.strip()[-200:]}")
    return adapters


def bt_power_on():
    """Best effort, for the daemon: never raises."""
    try:
        bluetoothctl("power", "on", timeout=10)
    except OSError:
        pass


def bt_info_is_ble(info, name=""):
    """Whether bluetoothctl's 'info' output (or device name) identifies a BLE-only
    dongle even when it wasn't heard in a live bleak scan (e.g. while connected)."""
    if BLE_NAME_RE.search(name or ""):
        return True
    if not info:
        return False
    if re.search(r"00001101-0000-1000-8000-00805f9b34fb|^\s*Class:\s*0x", info, re.I | re.M):
        return False
    low = info.lower()
    if re.search(r"^device\s+[0-9a-f:]{17}\s+\(random\)", low, re.M):
        return True
    if re.search(r"^\s*advertising(flags|data):", low, re.M):
        return True
    return any(u in low for u in (*KNOWN_SERVICES, "00001800-0000-1000-8000-00805f9b34fb",
                                  "00001801-0000-1000-8000-00805f9b34fb"))


def bt_devices(scan_seconds=8):
    """Nearby and known Bluetooth devices: [{address, name, likely_obd, ble}].
    ble is True for devices found by a Bluetooth LE scan (needs bleak) or known
    from BlueZ's cached GATT/advertising info.
    Raises BluetoothUnavailable when Bluetooth can't be used."""
    bt_ready()
    if scan_seconds:
        bluetoothctl("--timeout", str(max(1, int(scan_seconds))), "scan", "on",
                     timeout=scan_seconds + 5)
    code, out = bluetoothctl("devices", timeout=6)
    devices = {}
    for line in out.splitlines():
        m = re.match(r"^Device\s+([0-9A-F:]{17})\s*(.*)$", line.strip(), re.I)
        if m:
            name = m[2].strip()
            if name.replace("-", ":").upper() == m[1].upper():
                name = ""
            devices[m[1].upper()] = {"address": m[1].upper(), "name": name, "ble": False}
    # bluetoothctl lists Classic and LE devices alike; an LE scan tells them apart
    for d in ble_scan(min(scan_seconds, 6) if scan_seconds else 4):
        cur = devices.setdefault(d["address"], {"address": d["address"], "name": d["name"]})
        cur["ble"] = True
        cur["name"] = cur["name"] or d["name"]
    devices = list(devices.values())
    for d in devices:
        d["likely_obd"] = bool(OBD_NAME_RE.search(d["name"]))
        if not d["ble"] and BLE_NAME_RE.search(d["name"]):
            d["ble"] = True
        elif not d["ble"] and d["likely_obd"]:
            _, info = bluetoothctl("info", d["address"], timeout=3)
            d["ble"] = bt_info_is_ble(info, d["name"])
    devices.sort(key=lambda d: (not d["likely_obd"], d["name"] == "", d["name"].lower()))
    return devices


ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x01|\x02")
AUTH_ERRORS = re.compile(r"Authentication\w*|ConnectionAttemptFailed|le-connection-abort|"
                         r"Page Timeout|InProgress|Insufficient (Authentication|Encryption)|"
                         r"NotPermitted|NotAuthorized")
PAIRED_RE = re.compile(r"\b(Paired|Bonded):\s*yes\b|Pairing successful|AlreadyExists", re.I)


def pause_path():
    return status_path() + ".pause"


def pause_daemon(seconds):
    """Ask the logger to leave the Bluetooth adapter alone (it checks
    between connection attempts) until resume_daemon() or the time is up."""
    try:
        _write_atomic(pause_path(), json.dumps({"until": time.time() + seconds}))
    except OSError:
        pass


def resume_daemon():
    try:
        os.unlink(pause_path())
    except OSError:
        pass


def daemon_paused():
    try:
        with open(pause_path()) as f:
            return time.time() < float(json.load(f).get("until", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def pair_hint(text, ble, seen):
    """What to do about a failed pairing, from bluetoothctl's transcript."""
    if not seen:
        return ("The dongle wasn't seen. It has to be awake (plugged in, ignition on) and not "
                "connected to a phone or another app. An OBDLink CX sleeps when the car is off.")
    if ble:
        hint = ("The OBDLink CX (and similar BLE dongles) only accepts a new pairing in the "
                "first 5 minutes after power-on — and a BMW's OBD port stays powered when the "
                "car is off, so switching the ignition on doesn't reopen that window. Unplug "
                "the dongle, wait a few seconds, plug it back in, and press Pair straight away "
                "(passkey 123456). Close any phone apps that use it first.")
        if "Notify started" in text:
            hint += (" If this is an unencrypted BLE dongle (such as Vgate or Veepeak), it "
                     "needs no pairing — just Save to connect.")
        return hint
    if AUTH_ERRORS.search(text) or "Failed to pair" in text:
        return ("Check the PIN (usually 1234 or 0000) and that the dongle accepts pairing "
                "(some need a button pressed first).")
    return ""


def _clean_bt_tail(transcript, mac):
    """Strip readline prompt redraws, GATT table dumps and unrelated scan
    chatter from bluetoothctl's output so the last 12 lines show what happened."""
    out = []
    for raw in re.split(r"[\r\n]+", transcript):
        ln = re.sub(r"^(\[[^\]]+\][>#]\s*)+", "", raw).strip()
        if not ln:
            continue
        m = re.match(r"^\[(?:NEW|CHG|DEL)\]\s+Device\s+([0-9A-F:]{17})\b", ln, re.I)
        if m and m[1].upper() != mac.upper():
            continue
        if re.search(r"RSSI|TxPower|ManufacturerData|ServiceData|Advertising(Flags|Data)|"
                     r"\[DEL\]\s+Controller|^\s*[0-9a-f]{2}( [0-9a-f]{2})+|"
                     r"^\[(?:NEW|DEL)\]\s+(?:Primary |Secondary |Included )?"
                     r"(?:Service|Characteristic|Descriptor)\b|"
                     r"^/org/bluez/|^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$|"
                     r"^(?:Vendor specific|Client Characteristic Configuration|"
                     r"Characteristic User Description)$", ln, re.I):
            continue
        out.append(ln)
    return out[-12:]


def bt_pair(mac, pin="1234", timeout=35, ble=None, find_seconds=15):
    """Pair with and trust a dongle through bluetoothctl's agent: find it
    (bluetoothd forgets unpaired devices 30 s after a scan), pair, and answer
    the PIN / passkey / confirmation questions. ble says whether it's a
    Bluetooth LE dongle (for GATT on-demand pairing and failure advice).
    timeout defaults to 35 s so it outlasts the kernel's 30 s SMP_TIMEOUT while
    staying well within nginx's 120 s CGI timeout.
    Returns (ok, message and transcript tail)."""
    mac = mac.upper()
    if not MAC_RE.match(mac):
        raise ValueError(f"not a Bluetooth address: {mac!r}")
    if not re.fullmatch(r"\d{4,16}", pin or ""):
        raise ValueError("the PIN must be 4-16 digits")
    st = read_status()
    if st.get("state") == "connected" and str(st.get("device", "")).upper().endswith(mac):
        return True, "The logger is connected to this dongle already, so it needs no pairing."
    bt_ready()
    # the logger retries its dongle every few seconds; a connection attempt of
    # its own would make this pairing fail with "InProgress"
    pause_daemon(find_seconds + timeout + 55)
    try:
        deadline = time.monotonic() + 25
        while read_status().get("state") == "connecting" and time.monotonic() < deadline:
            time.sleep(0.3)
        return _bt_pair_session(mac, pin, timeout, ble, find_seconds)
    finally:
        resume_daemon()


def _bt_pair_session(mac, pin, timeout, ble, find_seconds):
    # Pass --agent KeyboardOnly at startup: without --agent, bluetoothctl auto-registers
    # its default agent on D-Bus startup, making an immediate "agent KeyboardOnly" +
    # "default-agent" race fail with "Failed to register agent object" / "No agent is registered".
    p = subprocess.Popen(["bluetoothctl", "--agent", "KeyboardOnly"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    buf = b""
    sent_upto = 0        # transcript already checked for prompts
    pin_sent = False
    answered_yes = set()

    def send(line):
        try:
            p.stdin.write(line.encode() + b"\n")
            p.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def text():
        return ANSI_RE.sub(b"", buf).decode("utf-8", "replace")

    def pump(until, seconds):
        """Read output until until(text) is true or the time is up."""
        nonlocal buf, sent_upto, pin_sent
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            t = text()
            pm = None if pin_sent else re.search(r"Enter PIN code:|Enter passkey", t[sent_upto:], re.I)
            if pm:
                send(pin)
                pin_sent = True
                sent_upto += pm.end()
            # Only answer armed "(yes/no):" prompts (not the preceding "Request confirmation"
            # notice, before bt_shell_prompt_input sets saved_prompt), and deduplicate readline
            # redraws of the same prompt line caused by interleaved [CHG] lines.
            base = sent_upto
            for m in re.finditer(r"([^\r\n]*\(yes/no\):)", t[base:], re.I):
                prompt = re.sub(r"\s+", " ", m[1]).strip().lower()
                if prompt not in answered_yes:
                    answered_yes.add(prompt)
                    send("yes")
                sent_upto = base + m.end()
            if until(t):
                return True
            r, _, _ = select.select([p.stdout], [], [], min(0.3, max(0.0, end - time.monotonic())))
            if r:
                chunk = os.read(p.stdout.fileno(), 4096)
                if not chunk:
                    return bool(until(text()))
                buf += chunk
        return bool(until(text()))

    def disconnected_since(pos):
        sub = text()[pos:]
        if "Connected: yes" in sub:
            sub = sub.split("Connected: yes", 1)[1]
        return bool(re.search(r"\bConnected:\s*no\b", sub, re.I))

    mac_re = re.escape(mac)
    ok = seen = False
    session_start = 0
    try:
        if not pump(lambda t: "Agent registered" in t, 2):
            send("agent KeyboardOnly")
            pump(lambda t: "Agent registered" in t or "already registered" in t, 2)
        start = len(text())
        send("default-agent")
        pump(lambda t: "Default agent request successful" in t[start:], 3)
        # Clear any stale or partial bond first: an old LE bond makes BlueZ return
        # AlreadyExists without re-pairing or page Classic BR/EDR (Page Timeout),
        # and removing also drops any leftover BlueZ connection to the dongle.
        start = len(text())
        send(f"remove {mac}")
        pump(lambda t: re.search(r"Device has been removed|not available|Failed to remove",
                                 t[start:], re.I), 3)
        # make sure bluetoothd knows the device and it's awake: wait for its advertising
        start = len(text())
        send("scan le" if ble else "scan on")
        if ble:
            pump(lambda t: re.search(rf"Discovery started|Invalid argument|Failed to set scan|"
                                     rf"(NEW|CHG)\]\s+Device\s+{mac_re}", t[start:], re.I), 2)
            if re.search(r"Invalid argument|Failed to set scan", text()[start:], re.I):
                start = len(text())
                send("scan on")
        seen = pump(lambda t: re.search(rf"(NEW|CHG)\]\s+Device\s+{mac_re}", t[start:], re.I),
                    find_seconds)
        if seen and ble is None:
            for ln in text()[start:].splitlines():
                if re.search(rf"Device\s+{mac_re}\b", ln, re.I) and BLE_NAME_RE.search(ln):
                    ble = True
                    break
        stop = len(text())
        send("scan off")
        pump(lambda t: re.search(r"Discovery stopped|Failed to stop|Failed to set scan",
                                 t[stop:], re.I), 2)
        session_start = len(text())
        if seen:
            smp_attempted = False
            if ble:
                # BLE OBD dongles like the OBDLink CX ignore bare GAP/SMP Pair() requests
                # (which open an HCI LE link with no GATT traffic) and instead trigger
                # pairing on-demand when a GATT client resolves services and subscribes to
                # notifications on FFF1 (or writes to FFF2).
                c_start = len(text())
                send(f"connect {mac}")
                pump(lambda t: ("Connection successful" in t[c_start:]
                                and re.search(r"ServicesResolved:\s*yes", t[c_start:], re.I))
                               or re.search(r"Failed to connect|not available", t[c_start:], re.I)
                               or disconnected_since(c_start),
                     min(15, max(5, timeout)))
                ok = bool(PAIRED_RE.search(text()[c_start:]))
                resolved = bool(re.search(r"ServicesResolved:\s*yes", text()[c_start:], re.I))
                if resolved and not ok and not disconnected_since(c_start):
                    notify_attr = _ble_gatt_attr(text()[c_start:], mac, KNOWN_BLE_NOTIFY,
                                                 "BMW_OBD_BLE_NOTIFY")
                    n_start = len(text())
                    send(f"gatt.select-attribute {notify_attr}")
                    send("gatt.notify on")
                    finished = pump(
                        lambda t: PAIRED_RE.search(t[c_start:])
                                  or re.search(r"Notify started|Failed to start notify|"
                                               r"No attribute selected|Unable to notify|"
                                               r"Attribute .* not available|Invalid command",
                                               t[n_start:], re.I)
                                  or disconnected_since(n_start),
                        timeout)
                    # Paired: yes and Notify started arrive on separate D-Bus signals; wait
                    # briefly for whichever came second (or an async SMP Security Request).
                    if PAIRED_RE.search(text()[c_start:]) and "Notify started" not in text()[n_start:]:
                        pump(lambda t: re.search(r"Notify started|Failed to start notify",
                                                 t[n_start:], re.I)
                                       or disconnected_since(n_start), 2)
                    elif "Notify started" in text()[n_start:] and not PAIRED_RE.search(text()[c_start:]):
                        pump(lambda t: PAIRED_RE.search(t[c_start:])
                                       or pin_sent or bool(answered_yes)
                                       or disconnected_since(n_start), 1.5)
                        if (pin_sent or answered_yes) and not PAIRED_RE.search(text()[c_start:]):
                            pump(lambda t: PAIRED_RE.search(t[c_start:])
                                           or AUTH_ERRORS.search(t[n_start:])
                                           or disconnected_since(n_start), timeout)
                    ok = bool(PAIRED_RE.search(text()[c_start:]))
                    # Some BLE dongles only demand encryption when the write characteristic
                    # (e.g. FFF2) is written rather than when FFF1 notifications are enabled.
                    if ("Notify started" in text()[n_start:] and not ok
                            and not (pin_sent or answered_yes)
                            and not AUTH_ERRORS.search(text()[n_start:])
                            and not disconnected_since(n_start)):
                        write_attr = _ble_gatt_attr(text()[c_start:], mac, KNOWN_BLE_WRITE,
                                                    "BMW_OBD_BLE_WRITE")
                        w_start = len(text())
                        send(f"gatt.select-attribute {write_attr}")
                        send("gatt.write 0x0d")
                        pump(lambda t: PAIRED_RE.search(t[c_start:])
                                       or pin_sent or bool(answered_yes)
                                       or re.search(r"Failed to write|No attribute selected|"
                                                    r"Unable to write", t[w_start:], re.I)
                                       or disconnected_since(w_start), 2)
                        if (pin_sent or answered_yes) and not PAIRED_RE.search(text()[c_start:]):
                            pump(lambda t: PAIRED_RE.search(t[c_start:])
                                           or re.search(r"Failed to write", t[w_start:], re.I)
                                           or AUTH_ERRORS.search(t[w_start:])
                                           or disconnected_since(w_start), timeout)
                        ok = bool(PAIRED_RE.search(text()[c_start:]))
                    if "Notify started" in text()[n_start:] and not disconnected_since(n_start):
                        stop_n = len(text())
                        send(f"gatt.select-attribute {notify_attr}")
                        send("gatt.notify off")
                        pump(lambda t: re.search(r"Notify stopped|Failed to stop|No attribute",
                                                 t[stop_n:], re.I)
                                       or disconnected_since(stop_n), 2)
                    smp_attempted = bool(
                        not finished or pin_sent or answered_yes
                        or AUTH_ERRORS.search(text()[n_start:])
                        or re.search(r"Failed to (start notify|write)", text()[n_start:], re.I)
                        or disconnected_since(n_start)
                    )
                    if not ok and not smp_attempted and not disconnected_since(c_start):
                        i_start = len(text())
                        send(f"info {mac}")
                        pump(lambda t: re.search(r"\bPaired:\s*(yes|no)\b|not available",
                                                 t[i_start:], re.I), 2)
                        ok = bool(PAIRED_RE.search(text()[c_start:]))
            if not ok and (not ble or not smp_attempted):
                p_start = len(text())
                send(f"pair {mac}")
                pump(lambda t: PAIRED_RE.search(t[p_start:])
                               or re.search(r"Failed to pair|not available", t[p_start:], re.I),
                     timeout)
                ok = bool(PAIRED_RE.search(text()[p_start:]))
            if ok:
                t_start = len(text())
                send(f"trust {mac}")
                pump(lambda t: re.search(r"trust succeeded|Trusted: yes", t[t_start:], re.I), 5)
                # bluetoothd keeps the BLE link connected after pairing; single-connection
                # dongles like the OBDLink CX stop advertising while connected, which makes
                # bleak's connection scan fail with "was not found".
                d_start = len(text())
                send(f"disconnect {mac}")
                pump(lambda t: re.search(r"Successful disconnected|Connected: no|"
                                         r"Failed to disconnect|not available",
                                         t[d_start:], re.I), 5)
            else:
                after = text()[session_start:]
                if "Attempting to pair" in after and "Failed to pair" not in after:
                    cp_start = len(text())
                    send(f"cancel-pairing {mac}")
                    pump(lambda t: re.search(r"Cancel pairing|Failed to cancel|not available",
                                             t[cp_start:], re.I), 2)
                if re.search(r"Attempting to (connect|pair)|Connected:\s*yes", after, re.I):
                    d_start = len(text())
                    send(f"disconnect {mac}")
                    pump(lambda t: re.search(r"Successful disconnected|Connected: no|"
                                             r"Failed to disconnect|not available",
                                             t[d_start:], re.I), 3)
        send("quit")
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        for f in (p.stdin, p.stdout):
            try:
                f.close()
            except OSError:
                pass
    t = text()
    tail = _clean_bt_tail(t, mac)
    message = "\n".join(tail)
    if not ok:
        hint = pair_hint(t, ble, seen)
        if hint:
            message = hint + "\n\n" + message
        detail(f"pairing {mac} failed: {hint or (tail[-1] if tail else 'no answer')}")
    else:
        detail(f"paired with {mac}")
    return ok, message


# ---------------------------------------------------------------------------
# Emulator (testing without a car)
# ---------------------------------------------------------------------------

class FakeCar:
    """Plausible values for a drive: accelerating, cruising, braking, stopping."""

    def __init__(self, supported=None):
        self.t0 = time.monotonic()
        self.supported = supported or {f.pid for f in FIELDS if f.pid is not None}

    def values(self, t=None):
        t = (time.monotonic() - self.t0) if t is None else t
        phase = t % 60
        if phase < 15:              # pull away
            speed, pedal = phase * 5, 45
        elif phase < 35:            # cruise
            speed, pedal = 75 + 5 * math.sin(phase), 25
        elif phase < 45:            # brake to a stop
            speed, pedal = max(0.0, 75 - (phase - 35) * 8), 14
        else:                       # stopped
            speed, pedal = 0.0, 14
        rpm = 800 + speed * 30 + (pedal - 14) * 20
        return {"speed": speed, "rpm": rpm, "throttle": 12 + pedal * 0.8, "accel_pedal": pedal,
                "engine_load": 20 + pedal, "map": 30 + pedal, "maf": rpm / 200,
                "timing_advance": 10 + speed / 10, "fuel_rate": 0.5 + pedal / 10,
                "coolant_temp": 90, "oil_temp": 95, "intake_temp": 30, "ambient_temp": 18,
                "fuel_level": 62.7, "voltage": 14.1, "baro": 101,
                "hv_soc": 78.4 - t / 600, "hv_voltage": 396 - pedal / 5,
                "hv_current": (pedal - 14) * 4 if speed else 0.0,
                "odometer": 12345.6 + t / 100}

    def answer(self, cmd):
        cmd = cmd.strip().upper().replace(" ", "")
        if cmd == "ATZ":
            return "\r\rELM327 v1.5"
        if cmd in ("ATRV",):
            return "14.1V"
        if cmd.startswith("ATDP"):
            return "AUTO, ISO 15765-4 (CAN 11/500)"
        if cmd.startswith("AT"):
            return "OK"
        if not re.fullmatch(r"01[0-9A-F]{2}\d?", cmd):
            return "?"
        pid = int(cmd[2:4], 16)
        if pid % 0x20 == 0:
            bits = 0
            for i in range(32):
                if pid + i + 1 in self.supported or (i == 31 and any(p > pid + 32 for p in self.supported)):
                    bits |= 1 << (31 - i)
            if pid and not any(p > pid for p in self.supported):
                return "NO DATA"
            return f"41{pid:02X}{bits:08X}"
        field = next((f for f in FIELDS if f.pid == pid), None)
        if field is None or pid not in self.supported:
            return "NO DATA"
        if pid in PID_ENCODERS:
            data = PID_ENCODERS[pid](self.values())
        else:
            data = field.encode(self.values()[field.key])
        return elm_format(bytes([0x41, pid]) + data)


def elm_format(msg):
    """msg as an ELM327 shows it (headers and spaces off): one line, or for
    more than 7 bytes the length and then one numbered line per CAN frame."""
    if len(msg) <= 7:
        return msg.hex().upper()
    lines = [f"{len(msg):03X}", "0:" + msg[:6].hex().upper()]
    rest, n = msg[6:], 1
    while rest:
        lines.append(f"{n % 16:X}:" + rest[:7].ljust(7, b"\0").hex().upper())
        rest, n = rest[7:], n + 1
    return "\r".join(lines)


def cmd_emulate(args):
    car = FakeCar()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(2)
    print(f"fake ELM327 on tcp:{args.host}:{srv.getsockname()[1]}", flush=True)

    def serve(conn):
        buf = b""
        with conn:
            while True:
                data = conn.recv(1024)
                if not data:
                    return
                buf += data
                while b"\r" in buf:
                    line, buf = buf.split(b"\r", 1)
                    if args.delay:
                        time.sleep(args.delay)
                    conn.sendall(car.answer(line.decode("ascii", "replace")).encode() + b"\r\r>")

    try:
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=serve, args=(conn,), daemon=True).start()
    except KeyboardInterrupt:
        return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def read_status():
    try:
        with open(status_path()) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return {"state": "not-running"}
    if time.time() - s.get("updated", 0) > 30 and s.get("state") not in ("stopped",):
        s["state"] = "not-running"
    return s


def cmd_run(args):
    global PLAIN_LOG
    PLAIN_LOG = args.plain
    return Daemon(args).run()


def cmd_status(args):
    print(json.dumps(read_status(), indent=1))
    return 0


def cmd_sidecar(args):
    start = datetime.datetime.strptime(args.stamp, "%Y-%m-%d_%H-%M-%S")
    cs = bmwcam.ClipSet(args.type)
    cs.clips["Front"] = bmwcam.Clip("", "", start, args.type, "Front", args.stamp)
    settings = load_settings()
    if args.record:
        settings["record"] = args.record.split(",")
    data = write_sidecars(args.output, cs, args.duration, settings, TelemetryLog(args.log_dir),
                          force=True)
    if data is None:
        print("no telemetry for that time", file=sys.stderr)
        return 1
    print(f"{len(data['samples'])} sample(s) -> {sidecar_paths(args.output)[0]}")
    return 0


def web_get():
    return {"settings": load_settings(), "status": read_status(),
            "fields": [f.describe() for f in FIELDS], "positions": list(POSITIONS),
            "bluetooth": bool(subprocess.run(["sh", "-c", "command -v bluetoothctl"],
                                             capture_output=True).returncode == 0),
            "ble": import_bleak() is not None,
            "obd_enabled": bmwcam.env("BMW_OBD", "true") == "true"}


def cmd_web(args):
    try:
        if args.action == "get":
            out = web_get()
        elif args.action == "set":
            body = json.loads(sys.stdin.read() or "{}")
            save_settings(body)
            out = web_get()
        elif args.action == "chart":
            out = web_chart(args.query)
        elif args.action == "scan":
            out = {"devices": bt_devices(args.seconds)}
        elif args.action == "pair":
            body = json.loads(sys.stdin.read() or "{}")
            ok, text = bt_pair(str(body.get("address", "")).upper(), str(body.get("pin") or "1234"),
                               ble=body.get("ble"))
            out = {"ok": ok, "output": text}
        else:
            raise ValueError(f"unknown action {args.action}")
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        print(json.dumps({"error": str(e) or type(e).__name__}))
        return 1
    except Exception as e:
        print(json.dumps({"error": f"internal error: {type(e).__name__}: {e}"}))
        return 1
    print(json.dumps(out))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="log the dongle's data (archiveloop starts this)")
    p.add_argument("--plain", action="store_true", help="no timestamps on stdout (archiveloop adds them)")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("status", help="what the daemon is doing")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("sidecar", help="write the sidecar files for one recording")
    p.add_argument("--stamp", required=True, help="recording start, YYYY-MM-DD_HH-MM-SS")
    p.add_argument("--type", default="Manual")
    p.add_argument("--duration", type=float, required=True)
    p.add_argument("--record", help="comma-separated fields (default: the settings')")
    p.add_argument("--log-dir", default=None)
    p.add_argument("-o", "--output", required=True, help="the composite's path (sidecars go next to it)")
    p.set_defaults(func=cmd_sidecar)
    p = sub.add_parser("web", help="JSON interface for cgi-bin/obd.sh")
    p.add_argument("action", choices=["get", "set", "scan", "pair", "chart"])
    p.add_argument("--seconds", type=float, default=8, help="scan time")
    p.add_argument("--query", default="", help="chart: since=EPOCH or minutes=N[&points=P]")
    p.set_defaults(func=cmd_web)
    p = sub.add_parser("emulate", help="fake ELM327 dongle on TCP for testing")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=35000)
    p.add_argument("--delay", type=float, default=0.02, help="seconds per answer")
    p.set_defaults(func=cmd_emulate)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
