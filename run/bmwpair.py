#!/usr/bin/env python3
"""bmwpair - Bluetooth LE pairing support for bmwobd.py.

Encrypted BLE dongles like the OBDLink CX don't pair through a plain
"pair" request: once a client connects and subscribes to the dongle's data
characteristic (FFF1, or writes FFF2), the dongle demands encryption and
BlueZ starts pairing by itself. BlueZ then asks the default pairing agent
for the passkey (123456 on the CX). So this module provides:

  BluezAgent    an org.bluez.Agent1 on the system bus (dbus-fast, which comes
                with bleak, or dbus-next), answering only for the dongle
                it was told about
  PairLog       a detailed, timestamped record of one pairing attempt:
                bmwobd's own steps, every question BlueZ asks the agent, and
                every change BlueZ reports for the dongle
  BtmonCapture  an HCI capture (btmon) of the attempt
  probe()       a report on everything pairing depends on (adapter, BlueZ
                and kernel versions, bond storage, the stored bond, the
                bluetoothd and kernel logs)
  save_report() / log_failure()
                keep it all when pairing fails: a report in the pairing
                directory (BMW_OBD_PAIR_DIR, by default
                /backingfiles/bmw_obd/pairing), and the pairing log in
                /mutable/bmw.log (the web UI's BMW Log) and the system log

Only the standard library is needed to import this module; the agent needs
dbus-fast or dbus-next and the capture needs btmon (part of bluez).
Bond keys never go into reports or logs: they're redacted.
"""

import asyncio
import collections
import importlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bmwcam  # noqa: E402

BT_STATE = "/var/lib/bluetooth"
AGENT_PATH = "/org/dashcam_usb/bmwobd/agent"
CAPABILITY = "KeyboardOnly"     # we type the dongle's passkey in
DEFAULT_PASSKEY = "123456"      # OBDLink CX
KEEP_REPORTS = 10
MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
# bond sections in /var/lib/bluetooth/<adapter>/<device>/info that make an LE bond
LTK_SECTIONS = ("LongTermKey", "PeripheralLongTermKey", "SlaveLongTermKey")
# Device1 properties that change too often to be worth logging
NOISY_PROPS = {"RSSI", "TxPower", "ManufacturerData", "ServiceData", "AdvertisingData",
               "AdvertisingFlags"}


def _stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S %Z")


def _fmt(v):
    if isinstance(v, BaseException):
        return repr(f"{type(v).__name__}: {v}")
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (bool, int, float)) or v is None:
        return str(v)
    s = str(v)
    return s if re.fullmatch(r"[\w.:/@+,-]*", s) and s else repr(s)


# ---------------------------------------------------------------------------
# The pairing log
# ---------------------------------------------------------------------------

class PairLog:
    """A timestamped record of one pairing (or connection) attempt. Safe to
    add to from any thread; old lines drop off past limit."""

    def __init__(self, mac, what, limit=3000):
        self.mac = mac.upper()
        self.what = what
        self.started = time.time()
        self.t0 = time.monotonic()
        self.lines = collections.deque(maxlen=limit)
        self.lock = threading.Lock()
        self.flags = set()
        self.add(f"{what} with {self.mac} started at {_stamp()}", pid=os.getpid())

    def add(self, event, **fields):
        dt = time.monotonic() - self.t0
        extra = " ".join(f"{k}={_fmt(v)}" for k, v in fields.items())
        line = f"+{dt:8.3f}s {event}" + (f" {extra}" if extra else "")
        with self.lock:
            self.lines.append(line)

    def flag(self, name):
        with self.lock:
            self.flags.add(name)

    def has(self, name):
        with self.lock:
            return name in self.flags

    def text(self):
        with self.lock:
            return "\n".join(self.lines)

    def saw(self, text):
        """Whether any line so far contains text."""
        with self.lock:
            return any(text in ln for ln in self.lines)

    def tail(self, n=12):
        with self.lock:
            return list(self.lines)[-n:]


# ---------------------------------------------------------------------------
# Bonds BlueZ has stored
# ---------------------------------------------------------------------------

def bond_info_paths(mac, root=None):
    root = root or BT_STATE
    out = []
    try:
        adapters = sorted(os.listdir(root))
    except OSError:
        return out
    for a in adapters:
        p = os.path.join(root, a, mac.upper(), "info")
        if os.path.exists(p):
            out.append(p)
    return out


def _info_sections(path):
    sections = {}
    cur = None
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            m = re.match(r"^\[(.+)\]$", line.strip())
            if m:
                cur = m[1]
                sections.setdefault(cur, [])
            elif cur is not None and line.strip():
                sections[cur].append(line)
    return sections


def redact_info_line(line):
    k, sep, v = line.partition("=")
    if sep and k.strip() in ("Key", "Rand", "EDiv", "EncryptionKey", "PIN"):
        return f"{k}=<redacted>"
    return line


def bond_state(mac, root=None):
    """What BlueZ has stored for mac: {"path", "sections", "ltk"}; None when
    nothing is stored; {"error": ...} when it can't be read (not root?)."""
    root = root or BT_STATE
    try:
        paths = bond_info_paths(mac, root)
    except OSError as e:
        return {"error": str(e)}
    for p in paths:
        try:
            sections = _info_sections(p)
        except OSError as e:
            return {"error": f"{p}: {e}"}
        return {"path": p, "sections": sorted(sections),
                "ltk": any(s in sections for s in LTK_SECTIONS),
                "link_key": "LinkKey" in sections}
    if not os.access(root, os.R_OK | os.X_OK) and os.path.exists(root):
        return {"error": f"can't read {root} (not root?)"}
    return None


def is_bonded(mac, root=None):
    """True/False, or None when it can't be told."""
    st = bond_state(mac, root)
    if st is None:
        return False
    if "error" in st:
        return None
    return bool(st.get("ltk") or st.get("link_key"))


def describe_bond(mac, root=None):
    st = bond_state(mac, root)
    if st is None:
        return "no bond stored"
    if "error" in st:
        return f"unknown ({st['error']})"
    keys = "LE bond (long term key)" if st["ltk"] else \
        ("Classic bond (link key)" if st["link_key"] else "no keys")
    return f"{keys}; sections {', '.join(st['sections']) or 'none'} in {st['path']}"


# ---------------------------------------------------------------------------
# The pairing agent
# ---------------------------------------------------------------------------

def dbus_api():
    """The D-Bus library bleak uses (dbus-fast, or dbus-next for old bleak),
    as a namespace, or None."""
    for name in ("dbus_fast", "dbus_next"):
        try:
            base = importlib.import_module(name)
            aio = importlib.import_module(name + ".aio")
            service = importlib.import_module(name + ".service")
        except Exception:
            continue
        return types.SimpleNamespace(
            name=name, version=getattr(base, "__version__", "?"), MessageBus=aio.MessageBus,
            BusType=base.BusType, Message=base.Message, MessageType=base.MessageType,
            Variant=base.Variant, DBusError=base.DBusError,
            ServiceInterface=service.ServiceInterface, method=service.method)
    return None


def device_mac(path):
    m = re.search(r"dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})", str(path or ""))
    return m[1].replace("_", ":").upper() if m else None


class Rejected(Exception):
    pass


class AgentPolicy:
    """What the agent answers. It only answers for the dongles it was told
    about (allow()), and records every question in the current PairLog (or
    the BMW log when there's none)."""

    def __init__(self, log=None):
        self.lock = threading.Lock()
        self.targets = {}           # MAC -> passkey/PIN string
        self.plog = None
        self.log = log              # fallback: a function taking one line
        self.requests = 0           # questions answered for a dongle

    def allow(self, mac, passkey=DEFAULT_PASSKEY):
        passkey = str(passkey or DEFAULT_PASSKEY)
        if not re.fullmatch(r"\d{1,16}", passkey):
            raise ValueError("the passkey must be digits")
        with self.lock:
            self.targets[mac.upper()] = passkey

    def forget(self, mac):
        with self.lock:
            self.targets.pop(mac.upper(), None)

    def watched(self, mac):
        with self.lock:
            return mac in self.targets

    def note(self, event, **fields):
        plog = self.plog
        if plog is not None:
            plog.add(event, **fields)
        elif self.log:
            extra = " ".join(f"{k}={_fmt(v)}" for k, v in fields.items())
            self.log(f"{event} {extra}".strip())

    def _target(self, device, what):
        mac = device_mac(device)
        with self.lock:
            key = self.targets.get(mac)
        if key is None:
            self.note(f"agent: {what} from {mac or device} refused (not the OBD dongle)")
            raise Rejected(f"{mac or device} isn't the OBD dongle")
        with self.lock:
            self.requests += 1
        if self.plog is not None:
            self.plog.flag("agent")
        return mac, key

    def request_pin_code(self, device):
        mac, key = self._target(device, "RequestPinCode")
        self.note("agent: BlueZ asked for the PIN code; answered", mac=mac, digits=len(key))
        return key

    def request_passkey(self, device):
        mac, key = self._target(device, "RequestPasskey")
        n = int(key)
        if n > 999999:
            self.note("agent: BlueZ asked for a passkey, but the configured one has more than 6 digits")
            raise Rejected("the passkey must be at most 6 digits")
        self.note("agent: BlueZ asked for the passkey; answered", mac=mac, digits=len(key))
        return n

    def display_passkey(self, device, passkey, entered):
        self.note("agent: DisplayPasskey", mac=device_mac(device), entered=entered)

    def display_pin_code(self, device, pincode):
        self.note("agent: DisplayPinCode", mac=device_mac(device))

    def request_confirmation(self, device, passkey):
        mac, _ = self._target(device, "RequestConfirmation")
        self.note("agent: BlueZ asked to confirm a numeric comparison; accepted", mac=mac,
                  value=f"{int(passkey):06d}")

    def request_authorization(self, device):
        mac, _ = self._target(device, "RequestAuthorization")
        self.note("agent: BlueZ asked to authorize just-works pairing; accepted", mac=mac)

    def authorize_service(self, device, uuid):
        mac, _ = self._target(device, "AuthorizeService")
        self.note("agent: BlueZ asked to authorize a service; accepted", mac=mac, uuid=uuid)

    def cancel(self):
        self.note("agent: Cancel - bluetoothd gave up on its question (the dongle stopped "
                  "pairing or it timed out)")
        if self.plog is not None:
            self.plog.flag("agent-cancel")

    def release(self):
        self.note("agent: Release - bluetoothd unregistered the agent")


def make_agent_interface(api, policy):
    """The org.bluez.Agent1 object for policy (needs the api's base classes,
    so it's made at run time)."""
    def guard(fn, *args):
        try:
            return fn(*args)
        except Rejected as e:
            raise api.DBusError("org.bluez.Error.Rejected", str(e))
        except api.DBusError:
            raise
        except Exception as e:
            policy.note("agent: internal error", error=e)
            raise api.DBusError("org.bluez.Error.Rejected", f"agent error: {e}")

    method = api.method

    class Agent(api.ServiceInterface):
        def __init__(self):
            super().__init__("org.bluez.Agent1")

        @method()
        def Release(self):
            guard(policy.release)

        @method()
        def RequestPinCode(self, device: "o") -> "s":
            return guard(policy.request_pin_code, device)

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):
            guard(policy.display_pin_code, device, pincode)

        @method()
        def RequestPasskey(self, device: "o") -> "u":
            return guard(policy.request_passkey, device)

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
            guard(policy.display_passkey, device, passkey, entered)

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):
            guard(policy.request_confirmation, device, passkey)

        @method()
        def RequestAuthorization(self, device: "o"):
            guard(policy.request_authorization, device)

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):
            guard(policy.authorize_service, device, uuid)

        @method()
        def Cancel(self):
            guard(policy.cancel)

    return Agent()


def _plain(v):
    """D-Bus values (Variants, nested) as plain Python values."""
    if hasattr(v, "signature") and hasattr(v, "value"):
        v = v.value
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).hex()
    return v


class BluezAgent:
    """A pairing agent registered with bluetoothd (as the default agent),
    on its own system-bus connection in a thread of its own. It also logs
    the BlueZ property changes of the dongles the policy watches."""

    def __init__(self, policy, capability=CAPABILITY, path=AGENT_PATH, api=None):
        self.api = api or dbus_api()
        if self.api is None:
            raise OSError("the pairing agent needs the dbus-fast Python module "
                          "(it comes with python3-bleak; or install python3-dbus-next)")
        self.policy = policy
        self.capability = capability
        self.path = path
        self.bus = None
        self.registered = False
        self.default = False
        self.loop = None
        self.thread = None

    # -- plumbing --
    def _start_loop(self):
        if self.thread is None or not self.thread.is_alive():
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self.loop.run_forever, name="bmwobd-agent",
                                           daemon=True)
            self.thread.start()

    def _run(self, coro, timeout=10):
        self._start_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except BaseException:
            fut.cancel()
            raise

    async def _call(self, interface, member, signature="", body=(), path="/org/bluez",
                    destination="org.bluez", ok_errors=()):
        api = self.api
        reply = await self.bus.call(api.Message(destination=destination, path=path,
                                                interface=interface, member=member,
                                                signature=signature, body=list(body)))
        if reply is None:
            return None
        if reply.message_type == api.MessageType.ERROR:
            if reply.error_name in ok_errors:
                return None
            detail = reply.body[0] if reply.body else ""
            raise OSError(f"{member}: {reply.error_name}" + (f": {detail}" if detail else ""))
        return reply.body

    def _on_message(self, msg):
        try:
            if msg.message_type != self.api.MessageType.SIGNAL:
                return None
            path = msg.path or ""
            mac = device_mac(path)
            if msg.member == "PropertiesChanged" and msg.body:
                iface = msg.body[0]
                changed = {k: _plain(v) for k, v in (msg.body[1] or {}).items()
                           if k not in NOISY_PROPS}
                if iface == "org.bluez.Device1" and mac and self.policy.watched(mac) and \
                        "/char" not in path and "/service" not in path and changed:
                    self.policy.note("bluez: dongle", **changed)
                    plog = self.policy.plog
                    if plog is not None:
                        if changed.get("Connected") is True:
                            plog.flag("bluez-connected")
                        if changed.get("Paired") is True or changed.get("Bonded") is True:
                            plog.flag("bluez-paired")
                elif iface == "org.bluez.Adapter1" and changed:
                    self.policy.note("bluez: adapter", **changed)
                elif iface == "org.bluez.GattCharacteristic1" and mac and \
                        self.policy.watched(mac) and "Notifying" in changed:
                    self.policy.note("bluez: characteristic", path=path.rsplit("/", 2)[-2:],
                                     Notifying=changed["Notifying"])
            elif msg.member == "Disconnected" and mac and self.policy.watched(mac):
                # BlueZ 5.73+: why the link went down (e.g. auth failure)
                self.policy.note("bluez: dongle disconnected",
                                 reason=" ".join(str(x) for x in (msg.body or [])))
            elif msg.member in ("InterfacesAdded", "InterfacesRemoved") and msg.body:
                obj = str(msg.body[0])
                omac = device_mac(obj)
                if omac and self.policy.watched(omac) and "/service" not in obj:
                    self.policy.note(f"bluez: {msg.member}", object=obj)
        except Exception as e:      # never let logging break the bus
            self.policy.note("agent: couldn't log a BlueZ signal", error=e)
        return None

    async def _connect(self):
        api = self.api
        if self.bus is None or not getattr(self.bus, "connected", True):
            self.registered = self.default = False
            bus = await api.MessageBus(bus_type=api.BusType.SYSTEM).connect()
            bus.export(self.path, make_agent_interface(api, self.policy))
            bus.add_message_handler(self._on_message)
            self.bus = bus
            await self._call("org.freedesktop.DBus", "AddMatch", "s",
                             ["type='signal',sender='org.bluez'"], path="/org/freedesktop/DBus",
                             destination="org.freedesktop.DBus")
            self.policy.note("agent: on the system bus", via=f"{api.name} {api.version}")

    async def _ensure(self, make_default):
        await self._connect()
        await self._call("org.bluez.AgentManager1", "RegisterAgent", "os",
                         [self.path, self.capability], ok_errors=("org.bluez.Error.AlreadyExists",))
        if not self.registered:
            self.policy.note("agent: registered with bluetoothd", capability=self.capability)
        self.registered = True
        if make_default:
            await self._call("org.bluez.AgentManager1", "RequestDefaultAgent", "o", [self.path])
            if not self.default:
                self.policy.note("agent: is the default agent")
            self.default = True

    def open(self, timeout=10):
        """Only connect to the bus (to read BlueZ's state), without registering."""
        try:
            self._run(self._connect(), timeout)
        except OSError:
            raise
        except Exception as e:
            raise OSError(f"couldn't connect to the system bus: {type(e).__name__}: {e}") from e

    def ensure(self, make_default=True, timeout=10):
        """Connect and register (again, e.g. after bluetoothd restarted);
        cheap when nothing changed. Raises OSError."""
        try:
            self._run(self._ensure(make_default), timeout)
        except OSError:
            raise
        except Exception as e:
            raise OSError(f"couldn't register the pairing agent: {type(e).__name__}: {e}") from e

    async def _objects(self):
        body = await self._call("org.freedesktop.DBus.ObjectManager", "GetManagedObjects", path="/")
        return body[0] if body else {}

    async def _device(self, mac):
        for path, ifaces in (await self._objects()).items():
            if "org.bluez.Device1" in ifaces and device_mac(path) == mac.upper() and \
                    "/service" not in path:
                return path, {k: _plain(v) for k, v in ifaces["org.bluez.Device1"].items()}
        return None, None

    def device_info(self, mac, timeout=5):
        """The dongle's BlueZ Device1 properties (without advertising noise), or None."""
        _, props = self._run(self._device(mac), timeout)
        if props is None:
            return None
        return {k: v for k, v in props.items() if k not in NOISY_PROPS}

    async def _adapters(self):
        return {p: {k: _plain(v) for k, v in i["org.bluez.Adapter1"].items()}
                for p, i in (await self._objects()).items() if "org.bluez.Adapter1" in i}

    def adapters(self, timeout=5):
        return self._run(self._adapters(), timeout)

    async def _set(self, path, iface, prop, sig, value):
        await self._call("org.freedesktop.DBus.Properties", "Set", "ssv",
                         [iface, prop, self.api.Variant(sig, value)], path=path)

    def make_pairable(self, timeout=5):
        """Turn on Pairable on adapters that have it off: without it BlueZ
        pairs without bonding, so the keys aren't kept. Returns what it did."""
        async def go():
            done = []
            for path, props in (await self._adapters()).items():
                if props.get("Pairable") is False:
                    await self._set(path, "org.bluez.Adapter1", "Pairable", "b", True)
                    done.append(path)
            return done
        return self._run(go(), timeout)

    def set_trusted(self, mac, timeout=5):
        async def go():
            path, _ = await self._device(mac)
            if path:
                await self._set(path, "org.bluez.Device1", "Trusted", "b", True)
            return bool(path)
        return self._run(go(), timeout)

    def remove_device(self, mac, timeout=10):
        """Forget the dongle (and its bond). Returns whether it was known."""
        async def go():
            path, _ = await self._device(mac)
            if not path:
                return False
            adapter = path.rsplit("/", 1)[0]
            await self._call("org.bluez.Adapter1", "RemoveDevice", "o", [path], path=adapter)
            return True
        return self._run(go(), timeout)

    def unregister(self, timeout=5):
        if self.bus is not None and self.registered:
            try:
                self._run(self._call("org.bluez.AgentManager1", "UnregisterAgent", "o",
                                     [self.path], ok_errors=("org.bluez.Error.DoesNotExist",)),
                          timeout)
                self.policy.note("agent: unregistered")
            except Exception as e:
                self.policy.note("agent: unregistering failed", error=e)
        self.registered = self.default = False

    def close(self):
        self.unregister()
        if self.bus is not None:
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread is not None:
            self.thread.join(2)
        if self.loop is not None and not self.loop.is_running():
            self.loop.close()
        self.thread = self.loop = None


# ---------------------------------------------------------------------------
# HCI captures (btmon)
# ---------------------------------------------------------------------------

KEY_FIELD_RE = re.compile(
    r"((?:[Ll]ong term key|LTK|[Kk]ey|IRK|CSRK|[Rr]andom(?: number| value)?|Rand|EDIV|DHKey|"
    r"[Cc]onfirm(?:ation)?(?: value)?|[Pp]ublic key(?: [XY])?|[Ss]ignature|PIN code|Passkey)"
    r"\b[^:\n]*:\s*)(0x)?([0-9a-fA-F]{2}(?:[ :]?[0-9a-fA-F]{2}){3,})")
LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{24,}\b")
HEXDUMP_RE = re.compile(r"^\s+(?:[0-9a-fA-F]{2} ){4,}")
DROP_BLOCK_RE = re.compile(r"Advertising Report|Device Found|Number of Completed Packets|"
                           r"Inquiry Result", re.I)
HIGHLIGHT_RE = re.compile(
    r"SMP|Pairing|Encryption|Security|Long Term Key|Disconnect|Connection Complete|"
    r"Error Response|Authentication|Passkey|Insufficient|Auth Failed|New Long Term Key|"
    r"User Confirmation|User Passkey|Status: (?!Success)|Reason:", re.I)


def redact_btmon(text):
    out = []
    for line in text.splitlines():
        if HEXDUMP_RE.match(line):
            continue
        line = KEY_FIELD_RE.sub(lambda m: m[1] + "<redacted>", line)
        line = LONG_HEX_RE.sub("<redacted>", line)
        out.append(line)
    return "\n".join(out)


def btmon_blocks(text):
    """btmon's decoded output as blocks: a line starting with <, >, @ or =
    and its indented detail lines."""
    blocks, cur = [], []
    for line in text.splitlines():
        if line[:1] in "<>@=" and cur:
            blocks.append(cur)
            cur = []
        if line.strip():
            cur.append(line)
    if cur:
        blocks.append(cur)
    return blocks


def filter_btmon(text):
    """Decoded capture without advertising and flow-control noise, keys redacted."""
    kept = ["\n".join(b) for b in btmon_blocks(text) if not DROP_BLOCK_RE.search("\n".join(b[:2]))]
    return redact_btmon("\n".join(kept))


def btmon_highlights(filtered, max_blocks=120):
    """The blocks that say how connecting, encryption and pairing went."""
    out = []
    for b in btmon_blocks(filtered):
        if HIGHLIGHT_RE.search("\n".join(b)):
            out.append("\n".join(b[:14]))
    if len(out) > max_blocks:
        out = out[:20] + [f"... {len(out) - max_blocks} more ..."] + out[-(max_blocks - 20):]
    return "\n".join(out)


class BtmonCapture:
    """btmon -w path while an attempt runs (needs root and btmon)."""

    def __init__(self, path, plog=None):
        self.path = path
        self.plog = plog
        self.proc = None
        self.error = None

    def _note(self, event, **f):
        if self.plog is not None:
            self.plog.add(event, **f)

    def start(self):
        exe = shutil.which("btmon")
        if not exe:
            self.error = "btmon isn't installed"
        elif hasattr(os, "geteuid") and os.geteuid() != 0:
            self.error = "btmon needs root"
        if self.error:
            self._note(f"no HCI capture: {self.error}")
            return False
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self.proc = subprocess.Popen([exe, "-w", self.path], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                         start_new_session=True)
        except OSError as e:
            self.error = str(e)
            self._note("no HCI capture: btmon didn't start", error=e)
            return False
        time.sleep(0.3)         # let it open the monitor socket
        if self.proc.poll() is not None:
            err = (self.proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self.error = err or f"btmon exited with {self.proc.returncode}"
            self._note("no HCI capture: btmon stopped", error=self.error)
            self.proc = None
            return False
        self._note("HCI capture started", file=self.path)
        return True

    def stop(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.send_signal(signal.SIGINT)
            p.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()
            p.wait()
        if p.stderr:
            p.stderr.close()
        try:
            os.chmod(self.path, 0o600)      # it holds the bond's keys
        except OSError:
            pass

    def discard(self):
        self.stop()
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def decode(self, timeout=30):
        """The capture decoded by btmon, filtered and redacted, or ''."""
        exe = shutil.which("btmon")
        if not exe or not os.path.exists(self.path):
            return ""
        try:
            r = subprocess.run([exe, "-r", self.path], capture_output=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            return f"(couldn't decode the capture: {e})"
        text = re.sub(r"\x1b\[[0-9;]*m", "", r.stdout.decode("utf-8", "replace"))
        return filter_btmon(text)


# ---------------------------------------------------------------------------
# The probe: what pairing depends on
# ---------------------------------------------------------------------------

def _cmd(args, timeout=8, max_lines=80, tail=True):
    exe = shutil.which(args[0]) if not os.path.isabs(args[0]) else args[0]
    if not exe or not os.path.exists(exe):
        return f"({args[0]} isn't installed)"
    try:
        r = subprocess.run([exe, *args[1:]], capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
        if r.returncode not in (0, None) and not out.strip():
            out = f"(exit code {r.returncode})"
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace") + f"\n(timed out after {timeout} s)"
    except OSError as e:
        out = f"({e})"
    out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|[\x01\x02]", "", out).replace("\r", "")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) > max_lines:
        lines = (["..."] + lines[-max_lines:]) if tail else (lines[:max_lines] + ["..."])
    return "\n".join(lines) or "(no output)"


def _read(path, default="(missing)"):
    try:
        with open(path, errors="replace") as f:
            return f.read().replace("\0", "").strip()
    except OSError as e:
        return default if getattr(e, "errno", None) == 2 else f"({e})"


def _module_version(name):
    try:
        from importlib import metadata
        return metadata.version(name)
    except Exception:
        pass
    try:
        mod = importlib.import_module(name)
        return getattr(mod, "__version__", "installed")
    except Exception:
        return "not installed"


def _bluetoothd():
    for p in ("/usr/libexec/bluetooth/bluetoothd", "/usr/lib/bluetooth/bluetoothd",
              shutil.which("bluetoothd") or ""):
        if p and os.path.exists(p):
            return p
    return "bluetoothd"


def bond_storage_report(root=None):
    root = root or BT_STATE
    mnt = _cmd(["findmnt", "--mountpoint", root], max_lines=5)
    if mnt.startswith("(exit code"):
        mnt = (f"{root} is not a mount point: bonds go to the root filesystem, which is "
               "read-only (setup bind-mounts /mutable/var/lib/bluetooth there)")
    lines = [mnt]
    if os.path.islink(root):
        lines.append(f"{root} is a link to {os.path.realpath(root)}")
    probe_file = os.path.join(root, ".bmwobd-write-test")
    try:
        with open(probe_file, "w") as f:
            f.write("x")
        os.unlink(probe_file)
        lines.append(f"{root} is writable")
    except OSError as e:
        lines.append(f"{root} is NOT writable: {e} - bonds can't be saved")
    try:
        st = os.statvfs(root)
        lines.append(f"free space: {st.f_bavail * st.f_frsize // 1024} KiB")
    except OSError:
        pass
    try:
        for a in sorted(os.listdir(root)):
            d = os.path.join(root, a)
            if os.path.isdir(d) and MAC_RE.match(a.upper()):
                devs = [n for n in sorted(os.listdir(d)) if MAC_RE.match(n.upper())]
                lines.append(f"adapter {a}: {len(devs)} stored device(s): {', '.join(devs) or 'none'}")
    except OSError as e:
        lines.append(f"can't list {root}: {e}")
    return "\n".join(lines)


def stored_device_report(mac, root=None):
    paths = bond_info_paths(mac, root)
    if not paths:
        return f"nothing stored for {mac} ({describe_bond(mac, root)})"
    out = []
    for p in paths:
        out.append(f"{p}:")
        try:
            for name, lines in sorted(_info_sections(p).items()):
                out.append(f"  [{name}]")
                out.extend("    " + redact_info_line(ln.strip()) for ln in lines)
        except OSError as e:
            out.append(f"  ({e})")
    out.append(f"verdict: {describe_bond(mac, root)}")
    return "\n".join(out)


def main_conf():
    text = _read("/etc/bluetooth/main.conf")
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    return "\n".join(lines) or "(all defaults)"


def adv_scan(mac, seconds):
    """What the dongle advertises (bleak), as text."""
    try:
        bleak = importlib.import_module("bleak")
    except Exception:
        return "(bleak isn't installed)"
    seen = {}

    def cb(device, adv):
        if device.address.upper() == mac.upper():
            seen["n"] = seen.get("n", 0) + 1
            seen["name"] = adv.local_name or device.name
            seen["rssi"] = getattr(adv, "rssi", None)
            seen["uuids"] = list(adv.service_uuids or [])
            seen["manufacturer"] = {k: bytes(v).hex() for k, v in (adv.manufacturer_data or {}).items()}
            seen["tx_power"] = getattr(adv, "tx_power", None)

    async def go():
        scanner = bleak.BleakScanner(detection_callback=cb)
        await scanner.start()
        await asyncio.sleep(seconds)
        await scanner.stop()
    try:
        asyncio.run(asyncio.wait_for(go(), seconds + 10))
    except Exception as e:
        return f"(scan failed: {type(e).__name__}: {e})"
    if not seen:
        return f"{mac} wasn't heard in {seconds:g} s (asleep, out of range, connected elsewhere, or not advertising)"
    return "\n".join(f"{k}: {v}" for k, v in seen.items())


def probe(mac=None, scan_seconds=0, agent=None, extra=()):
    """A report on everything pairing depends on. Never raises. extra is
    [(title, text)] added at the end."""
    sections = []

    def add(title, fn):
        try:
            text = fn() if callable(fn) else fn
        except Exception as e:
            text = f"(failed: {type(e).__name__}: {e})"
        sections.append((title, text))

    add("system", lambda: "\n".join([
        f"time: {_stamp()}",
        f"board: {_read('/proc/device-tree/model', '?')}",
        f"OS: {next((ln.split('=', 1)[1].strip(chr(34)) for ln in _read('/etc/os-release', '').splitlines() if ln.startswith('PRETTY_NAME=')), '?')}",
        f"kernel: {platform.release()} {platform.machine()}",
        f"uptime: {_read('/proc/uptime', '?').split(' ')[0]} s",
        f"python: {sys.version.split()[0]}",
    ]))
    add("bluetooth software", lambda: "\n".join([
        f"bluetoothd: {_cmd([_bluetoothd(), '--version'], max_lines=1, tail=False)}",
        f"bluetoothctl: {_cmd(['bluetoothctl', '--version'], max_lines=1, tail=False)}",
        f"btmon: {'installed' if shutil.which('btmon') else 'not installed'}",
        f"bleak: {_module_version('bleak')}",
        f"dbus-fast: {_module_version('dbus_fast')}",
        f"dbus-next: {_module_version('dbus_next')}",
        f"bluetooth.service: {_cmd(['systemctl', 'is-active', 'bluetooth'], max_lines=1, tail=False)}",
    ]))
    add("adapter (bluetoothctl show)", lambda: _cmd(["bluetoothctl", "show"], timeout=6))
    if agent is not None:
        add("adapter (D-Bus)", lambda: json.dumps(agent.adapters(), indent=1, default=str))
    # btmgmt keeps running when it isn't on a terminal, and its output stays in
    # its buffer when it's stopped: run it unbuffered
    add("adapter (btmgmt info: le, bondable, secure-conn, privacy...)", lambda: _cmd(
        (["stdbuf", "-o0"] if shutil.which("stdbuf") else []) + ["btmgmt", "info"],
        timeout=4, max_lines=40))
    add("rfkill", lambda: _cmd(["rfkill", "list", "bluetooth"], max_lines=10))
    add("bond storage", bond_storage_report)
    if mac:
        add(f"dongle {mac} (bluetoothctl info)", lambda: _cmd(["bluetoothctl", "info", mac], timeout=6))
        if agent is not None:
            add(f"dongle {mac} (D-Bus)",
                lambda: json.dumps(agent.device_info(mac), indent=1, default=str))
        add(f"dongle {mac} (stored bond, keys redacted)", lambda: stored_device_report(mac))
        if scan_seconds:
            add(f"dongle {mac} advertising ({scan_seconds:g} s scan)", lambda: adv_scan(mac, scan_seconds))
    add("/etc/bluetooth/main.conf (settings that differ from the comments)", main_conf)
    add("bluetoothd log (this boot)",
        lambda: _cmd(["journalctl", "-u", "bluetooth", "-b", "--no-pager", "-n", "80",
                      "-o", "short-precise"], timeout=10))
    add("kernel log (Bluetooth lines)", lambda: "\n".join(
        [ln for ln in _cmd(["dmesg", "-T"], timeout=8, max_lines=100000).splitlines()
         if re.search(r"bluetooth|hci\d|btusb|btrtl|btbcm|smp|l2cap", ln, re.I)][-40:])
        or "(none)")
    for title, text in extra:
        add(title, text)
    return "\n\n".join(f"====== {t} ======\n{x}" for t, x in sections)


# ---------------------------------------------------------------------------
# Keeping it when pairing fails
# ---------------------------------------------------------------------------

def report_names(directory):
    try:
        return sorted((n for n in os.listdir(directory) if n.startswith("pair_") and n.endswith(".txt")
                       and not n.endswith(".btmon.txt")), reverse=True)
    except OSError:
        return []


def prune_reports(directory, keep=KEEP_REPORTS):
    for n in report_names(directory)[keep:]:
        stem = n[:-len(".txt")]
        for suffix in (".txt", ".btmon.txt", ".btsnoop"):
            try:
                os.unlink(os.path.join(directory, stem + suffix))
            except OSError:
                pass


def save_report(directory, plog, reason, probe_text="", capture=None, keep=KEEP_REPORTS):
    """Write the report for a failed attempt (and keep its capture). Returns
    the report's path, or None when it couldn't be written."""
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(plog.started))
    stem = os.path.join(directory, f"pair_{stamp}_{plog.mac.replace(':', '')}")
    parts = [f"bmwobd pairing report: {plog.what} with {plog.mac}",
             f"started {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(plog.started))}, "
             f"saved {_stamp()}",
             f"result: FAILED - {reason}", "",
             "====== what happened (pairing log) ======", plog.text()]
    if capture is not None:
        capture.stop()
        decoded = capture.decode()
        if decoded:
            try:
                with open(stem + ".btmon.txt", "w") as f:
                    f.write(decoded + "\n")
            except OSError:
                pass
            try:        # captures are made in /tmp: keep the raw one with the report
                if capture.path != stem + ".btsnoop":
                    shutil.move(capture.path, stem + ".btsnoop")
                    capture.path = stem + ".btsnoop"
                os.chmod(capture.path, 0o600)
            except OSError:
                pass
            parts += ["", "====== HCI capture highlights (btmon, keys redacted) ======",
                      btmon_highlights(decoded) or "(nothing about connecting or pairing)",
                      f"(whole capture: {stem}.btmon.txt; raw, for Wireshark: {stem}.btsnoop)"]
        else:
            parts += ["", "====== HCI capture ======", capture.error or "(empty)"]
            capture.discard()
    if probe_text:
        parts += ["", probe_text]
    try:
        with open(stem + ".txt", "w") as f:
            f.write("\n".join(parts) + "\n")
    except OSError:
        return None
    prune_reports(directory, keep)
    return stem + ".txt"


def save_probe(directory, text):
    """Keep the latest probe (bmwobd.py bt-probe --save, the Diagnostics button)."""
    try:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "probe_latest.txt")
        with open(path, "w") as f:
            f.write(text + "\n")
        return path
    except OSError:
        return None


def latest_report(directory):
    names = report_names(directory)
    return os.path.join(directory, names[0]) if names else None


def to_syslog(lines, priority="warning"):
    try:
        import syslog
        syslog.openlog("bmwobd", syslog.LOG_PID, syslog.LOG_DAEMON)
        prio = getattr(syslog, f"LOG_{priority.upper()}", syslog.LOG_WARNING)
        for ln in lines:
            syslog.syslog(prio, ln)
        syslog.closelog()
        return True
    except Exception:
        return False


def log_failure(plog, reason, report=None, max_lines=400):
    """The pairing log into /mutable/bmw.log (BMW_LOG_FILE, the web UI's BMW
    Log; stderr when it isn't set) and the system log."""
    head = f"pairing debug {plog.mac}"
    lines = [f"{head}: {plog.what} FAILED: {reason}"]
    body = plog.text().splitlines()
    if len(body) > max_lines:
        lines.append(f"{head}: ({len(body) - max_lines} earlier lines are in the report)")
        body = body[-max_lines:]
    lines += [f"{head}: {ln}" for ln in body]
    if report:
        lines.append(f"{head}: full report: {report}")
    stamp = bmwcam.log_stamp()
    text = "\n".join(f"{stamp}: bmwobd: {ln}" for ln in lines)
    if not bmwcam.append_log_file(text):
        print(text, file=sys.stderr, flush=True)
    to_syslog(lines)
    return lines


# ---------------------------------------------------------------------------
# Command line: python3 bmwpair.py [MAC] (bmwobd.py bt-probe does more)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print(probe(sys.argv[1].upper() if len(sys.argv) > 1 else None))
