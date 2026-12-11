#!/usr/bin/env python3
"""netcaps - find out how this board's networking is set up and what its
Wi-Fi chip can do.

Boards run different network software depending on the OS image:

  networkmanager    NetworkManager (Raspberry Pi OS Bookworm and later, desktop
                    images, Armbian images that use it, netplan with the
                    NetworkManager renderer)
  netplan-networkd  netplan rendering to systemd-networkd, with netplan's own
                    wpa_supplicant (Armbian and Ubuntu server images)
  networkd          systemd-networkd with wpa_supplicant@IFACE
  dhcpcd            dhcpcd with /etc/wpa_supplicant/wpa_supplicant.conf
                    (Raspberry Pi OS Bullseye and earlier)
  ifupdown          /etc/network/interfaces with wpa_supplicant
  iwd               iwd
  connman           ConnMan
  unknown           none of the above

Setup (configure-ap.sh) and the web UI (dashcam_settings.py) both use this,
so they agree on how saved Wi-Fi networks are stored and how the access point
is built:

  access point method   stacks
  networkmanager        networkmanager
  hostapd-networkd      netplan-networkd, networkd
  hostapd-dnsmasq       dhcpcd, ifupdown
  (none)                iwd, connman, unknown

Usage:
    netcaps.py            JSON, for people and the web UI
    netcaps.py --shell    NET_*=value lines for setup scripts to eval
"""

import argparse
import contextlib
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

AP_IFACE = "ap0"
AP_CONNECTION = "DASHCAM_USB_AP"                       # NetworkManager
HOSTAPD_CONF = "/etc/hostapd/dashcam-usb-ap.conf"      # hostapd-networkd
AP_UNIT = "dashcam-usb-ap.service"
AP_NETWORK_FILE = "/etc/systemd/network/05-dashcam-usb-ap.network"
LEGACY_HOSTAPD_CONF = "/etc/hostapd/hostapd.conf"      # hostapd-dnsmasq
NETPLAN_DIR = "/etc/netplan"
NETPLAN_WIFI_FILE = "/etc/netplan/60-dashcam-usb-wifi.yaml"
WPA_CONF = "/etc/wpa_supplicant/wpa_supplicant.conf"
IWD_DIR = "/var/lib/iwd"

SBIN_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

STACK_LABELS = {
    "networkmanager": "NetworkManager",
    "netplan-networkd": "netplan with systemd-networkd",
    "networkd": "systemd-networkd with wpa_supplicant",
    "dhcpcd": "dhcpcd with wpa_supplicant (older Raspberry Pi OS)",
    "ifupdown": "ifupdown with wpa_supplicant",
    "iwd": "iwd",
    "connman": "ConnMan",
    "unknown": "not recognized",
}

AP_METHOD_LABELS = {
    "networkmanager": "a NetworkManager connection on ap0",
    "hostapd-networkd": "hostapd on ap0, addresses from systemd-networkd",
    "hostapd-dnsmasq": "hostapd on ap0, addresses from dnsmasq",
}


class System:
    """Access to the board. Tests replace it, or point root at a directory."""

    def __init__(self, root="/"):
        self.root = root

    def path(self, p):
        return os.path.join(self.root, p.lstrip("/")) if self.root != "/" else p

    def exists(self, p):
        return os.path.exists(self.path(p))

    def read(self, p):
        try:
            with open(self.path(p), errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def glob(self, pattern):
        base = self.path("/")
        out = sorted(glob.glob(self.path(pattern)))
        if self.root == "/":
            return out
        return ["/" + os.path.relpath(p, base) for p in out]

    def listdir(self, p):
        try:
            return sorted(os.listdir(self.path(p)))
        except OSError:
            return []

    def driver(self, iface):
        try:
            return os.path.basename(os.readlink(self.path(f"/sys/class/net/{iface}/device/driver")))
        except OSError:
            return None

    def which(self, name):
        return shutil.which(name, path=os.environ.get("PATH", "") + ":" + SBIN_PATH)

    def run(self, argv, timeout=10):
        """stdout of argv, or None when it couldn't run or failed."""
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def units_active(self, units):
        """{unit: bool} in one systemctl call."""
        if not units or not self.which("systemctl"):
            return {u: False for u in units}
        try:
            r = subprocess.run(["systemctl", "is-active", *units], capture_output=True, text=True,
                               timeout=10)
        except (OSError, subprocess.SubprocessError):
            return {u: False for u in units}
        states = r.stdout.split()
        return {u: (states[i] == "active" if i < len(states) else False)
                for i, u in enumerate(units)}


# ---------------------------------------------------------------------------
# Parsing iw output
# ---------------------------------------------------------------------------

def freq_to_channel(freq):
    if not freq:
        return None
    if freq == 2484:
        return 14
    if 2412 <= freq <= 2472:
        return (freq - 2407) // 5
    if 5000 <= freq <= 5900:
        return (freq - 5000) // 5
    if 5955 <= freq <= 7115:
        return (freq - 5950) // 5
    return None


def band_of(freq):
    if not freq:
        return None
    if 2400 <= freq < 2500:
        return "2.4 GHz"
    if 4900 <= freq < 5925:
        return "5 GHz"
    if 5925 <= freq <= 7125:
        return "6 GHz"
    return None


def parse_iw_dev(out):
    """[{phy, name, type, ssid, freq, channel, addr}] from `iw dev`."""
    ifaces, phy, cur = [], None, None
    for line in (out or "").splitlines():
        s = line.strip()
        m = re.match(r"^phy#(\d+)", s)
        if m:
            phy, cur = f"phy{m[1]}", None
            continue
        m = re.match(r"^Interface\s+(\S+)", s)
        if m:
            cur = {"phy": phy, "name": m[1], "type": None, "ssid": None, "freq": None,
                   "channel": None, "addr": None}
            ifaces.append(cur)
            continue
        if s.startswith("Unnamed/non-netdev interface"):
            cur = None
            continue
        if cur is None:
            continue
        if s.startswith("type "):
            cur["type"] = s[5:].strip()
        elif s.startswith("ssid "):
            cur["ssid"] = s[5:]
        elif s.startswith("addr "):
            cur["addr"] = s[5:].strip()
        else:
            m = re.match(r"^channel\s+(\d+)\s+\((\d+)(?:\.\d+)?\s*MHz\)", s)
            if m:
                cur["channel"], cur["freq"] = int(m[1]), int(m[2])
    return ifaces


def parse_iw_link(out):
    """{ssid, freq} of the network `iw dev IFACE link` shows, or None."""
    if not out or not out.startswith("Connected"):
        return None
    link = {"ssid": None, "freq": None}
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("SSID:"):
            link["ssid"] = s[5:].strip()
        elif s.startswith("freq:"):
            with contextlib.suppress(ValueError, IndexError):
                link["freq"] = int(float(s.split()[1]))
    return link


def parse_combinations(text):
    """The `valid interface combinations` of `iw phy PHY info`, as
    [{"limits": [(set(types), max)], "total": n, "channels": n}]."""
    lines = text.splitlines()
    out, block = [], []
    for i, line in enumerate(lines):
        if "valid interface combinations" in line:
            indent = len(line) - len(line.lstrip())
            for nxt in lines[i + 1:]:
                if not nxt.strip() or len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                block.append(nxt.strip())
            break
    for combo in " ".join(block).split("* ")[1:]:
        limits = [({t.strip() for t in m[1].split(",") if t.strip()}, int(m[2]))
                  for m in re.finditer(r"#\{([^}]*)\}\s*<=\s*(\d+)", combo)]
        total = re.search(r"total\s*<=\s*(\d+)", combo)
        chans = re.search(r"#channels\s*<=\s*(\d+)", combo)
        out.append({"limits": limits, "total": int(total[1]) if total else None,
                    "channels": int(chans[1]) if chans else 1})
    return out


def concurrency(combos):
    """Whether a combination allows a client (managed) and an access point
    at once: {"supported": True/False/None, "channels": n}. None = the
    driver didn't say."""
    if not combos:
        return {"supported": None, "channels": None}
    best = None
    for c in combos:
        if c["total"] is not None and c["total"] < 2:
            continue
        lim = c["limits"]
        # one managed and one AP interface fit: in two groups, or twice in one
        fits = any("managed" in t1 and "AP" in t2 and (n1 >= 2 if i == j else n1 >= 1 and n2 >= 1)
                   for i, (t1, n1) in enumerate(lim) for j, (t2, n2) in enumerate(lim))
        if fits:
            best = max(best or 0, c["channels"])
    return {"supported": best is not None, "channels": best}


def parse_phy_info(text):
    """{modes, bands, combinations} from `iw phy PHY info`."""
    modes, bands = [], set()
    in_modes = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Supported interface modes:"):
            in_modes = True
            continue
        if in_modes:
            if s.startswith("* "):
                modes.append(s[2:].strip())
                continue
            in_modes = False
        m = re.match(r"^\*\s+(\d+)(?:\.\d+)?\s*MHz", s)
        if m and "disabled" not in s:
            b = band_of(int(m[1]))
            if b:
                bands.add(b)
    order = ["2.4 GHz", "5 GHz", "6 GHz"]
    return {"modes": modes, "bands": [b for b in order if b in bands],
            "combinations": parse_combinations(text)}


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def wifi_interfaces(sysm):
    """Wireless interfaces from sysfs, the board's own access point last."""
    names = [n for n in sysm.listdir("/sys/class/net") if sysm.exists(f"/sys/class/net/{n}/wireless")]
    return sorted(names, key=lambda n: (n == AP_IFACE, n))


def netplan_files(sysm):
    return [p for p in sysm.glob(NETPLAN_DIR + "/*.yaml") + sysm.glob(NETPLAN_DIR + "/*.yml")]


def netplan_renderer(sysm):
    """'NetworkManager', 'networkd' or None, from the netplan files (the last
    file to set it wins, as in netplan)."""
    renderer = None
    for p in sorted(netplan_files(sysm), key=os.path.basename):
        for m in re.finditer(r"^\s*renderer:\s*['\"]?(\w+)", sysm.read(p), re.M):
            renderer = m[1]
    return renderer


def interfaces_mentions(sysm, iface):
    text = sysm.read("/etc/network/interfaces")
    for p in sysm.glob("/etc/network/interfaces.d/*"):
        text += "\n" + sysm.read(p)
    return bool(re.search(rf"^\s*(iface|allow-hotplug|auto)\s+.*\b{re.escape(iface)}\b", text, re.M))


def detect_stack(sysm, iface, active):
    has = sysm.which
    if active.get("NetworkManager.service") and has("nmcli"):
        return "networkmanager"
    if active.get("iwd.service"):
        return "iwd"
    if active.get("connman.service"):
        return "connman"
    plan = netplan_files(sysm)
    if plan and has("netplan") and (active.get("systemd-networkd.service")
                                    or active.get(f"netplan-wpa-{iface}.service")):
        return "netplan-networkd"
    if active.get("systemd-networkd.service"):
        return "networkd"
    if sysm.exists(WPA_CONF):
        if active.get("dhcpcd.service"):
            return "dhcpcd"
        if iface and interfaces_mentions(sysm, iface):
            return "ifupdown"
        return "dhcpcd" if has("dhcpcd") else "ifupdown"
    return "unknown"


def wifi_backend_for(sysm, stack, iface, active):
    """How saved Wi-Fi networks are kept: {"kind", "store", "reason"}.
    kind: networkmanager, netplan, wpa_supplicant, iwd or none."""
    if not iface:
        return {"kind": "none", "store": None, "reason": "This board has no Wi-Fi interface."}
    if stack == "networkmanager":
        return {"kind": "networkmanager", "store": "NetworkManager connection profiles",
                "reason": ""}
    if stack == "netplan-networkd":
        return {"kind": "netplan", "store": NETPLAN_WIFI_FILE,
                "generated": f"/run/netplan/wpa-{iface}.conf", "reason": ""}
    if stack == "networkd":
        own = f"/etc/wpa_supplicant/wpa_supplicant-{iface}.conf"
        if sysm.exists(own) or active.get(f"wpa_supplicant@{iface}.service"):
            return {"kind": "wpa_supplicant", "store": own, "reason": ""}
        if sysm.exists(WPA_CONF):
            return {"kind": "wpa_supplicant", "store": WPA_CONF, "reason": ""}
        return {"kind": "none", "store": None,
                "reason": f"systemd-networkd runs here, but no wpa_supplicant is set up for {iface} "
                          f"(expected {own})."}
    if stack in ("dhcpcd", "ifupdown"):
        return {"kind": "wpa_supplicant", "store": WPA_CONF, "reason": "",
                "legacy": True}
    if stack == "iwd":
        return {"kind": "iwd", "store": IWD_DIR, "reason": ""}
    if stack == "connman":
        return {"kind": "none", "store": None,
                "reason": "ConnMan manages Wi-Fi here; add networks with connmanctl."}
    return {"kind": "none", "store": None,
            "reason": "The board's network software wasn't recognized, so saved networks can't "
                      "be managed from here."}


def ap_method_for(stack):
    if stack == "networkmanager":
        return "networkmanager", ""
    if stack in ("netplan-networkd", "networkd"):
        return "hostapd-networkd", ""
    if stack in ("dhcpcd", "ifupdown"):
        return "hostapd-dnsmasq", ""
    if stack == "iwd":
        return None, ("iwd manages the Wi-Fi chip by itself and can't share it with a separate "
                      "access point. Switch the board to NetworkManager or systemd-networkd "
                      "with wpa_supplicant to use one.")
    if stack == "connman":
        return None, "ConnMan isn't supported for the access point; use NetworkManager or netplan."
    return None, ("The board's network software wasn't recognized (none of NetworkManager, "
                  "netplan, systemd-networkd, dhcpcd, ifupdown is in use).")


def detect(sysm=None):
    sysm = sysm or System()
    ifaces = wifi_interfaces(sysm)
    iw = sysm.which("iw")
    devs = parse_iw_dev(sysm.run(["iw", "dev"])) if iw else []
    client_names = [d["name"] for d in devs if d["type"] == "managed"]
    iface = next((n for n in client_names if n in ifaces), None) or \
        next((n for n in ifaces if n != AP_IFACE), None) or (client_names[0] if client_names else None)
    dev = next((d for d in devs if d["name"] == iface), None)
    ap_dev = next((d for d in devs if d["type"] == "AP"), None)

    units = ["NetworkManager.service", "systemd-networkd.service", "iwd.service",
             "connman.service", "dhcpcd.service", "wpa_supplicant.service", "hostapd.service",
             "dnsmasq.service", AP_UNIT]
    if iface:
        units += [f"wpa_supplicant@{iface}.service", f"netplan-wpa-{iface}.service"]
    active = sysm.units_active(units)

    stack = detect_stack(sysm, iface, active)
    label = STACK_LABELS[stack]
    if stack == "networkmanager" and netplan_files(sysm) and netplan_renderer(sysm) == "NetworkManager":
        label += " (configured through netplan)"

    # the chip
    phy = (dev or {}).get("phy")
    if not phy and iface:
        name = sysm.read(f"/sys/class/net/{iface}/phy80211/name").strip()
        phy = name or None
    info = parse_phy_info(sysm.run(["iw", "phy", phy, "info"]) or "") if (iw and phy) else \
        {"modes": [], "bands": [], "combinations": []}
    conc = concurrency(info["combinations"])
    driver = sysm.driver(iface) if iface else None

    # what the client is connected to
    link = None
    if iface and iw:
        link = parse_iw_link(sysm.run(["iw", "dev", iface, "link"]))
        if link and not link["freq"] and dev:
            link["freq"] = dev["freq"]
    if link:
        link["channel"] = freq_to_channel(link["freq"])
        link["band"] = band_of(link["freq"])

    wifi = wifi_backend_for(sysm, stack, iface, active)

    # the access point
    method, reason = ap_method_for(stack)
    notes = []
    if not iface:
        method, reason = None, "This board has no Wi-Fi interface."
    elif method:
        if not iw:
            notes.append("The iw tool isn't installed yet; setup installs it.")
        elif info["modes"] and "AP" not in info["modes"]:
            method, reason = None, f"The Wi-Fi chip ({driver or phy}) can't act as an access point."
        elif conc["supported"] is False:
            method, reason = None, (f"The Wi-Fi chip ({driver or phy}) can't run an access point "
                                    "while it's connected to a network.")
        elif conc["supported"] is None:
            notes.append("The Wi-Fi driver doesn't say whether it can run an access point alongside "
                         "a network connection; setup tries anyway.")
        elif conc["channels"] == 1:
            notes.append("The Wi-Fi chip has to use the same channel for the access point and the "
                         "network it's connected to, so the access point follows that network.")
    configured = False
    if method == "networkmanager":
        out = sysm.run(["nmcli", "-t", "-f", "NAME", "connection", "show"]) or ""
        configured = AP_CONNECTION in out.splitlines()
    elif method == "hostapd-networkd":
        configured = sysm.exists(HOSTAPD_CONF) and sysm.exists(f"/etc/systemd/system/{AP_UNIT}")
    elif method == "hostapd-dnsmasq":
        configured = f"interface={AP_IFACE}" in sysm.read(LEGACY_HOSTAPD_CONF)
    running = ap_dev is not None
    packages = {p: sysm.which(p) is not None
                for p in ("iw", "hostapd", "dnsmasq", "wpa_supplicant", "nmcli", "netplan",
                          "iwctl", "dhcpcd")}
    needs = {"hostapd-networkd": ["iw", "hostapd"], "hostapd-dnsmasq": ["iw", "hostapd", "dnsmasq"],
             "networkmanager": ["iw"]}.get(method, [])
    missing = [p for p in needs if not packages[p]]

    return {
        "stack": stack,
        "stack_label": label,
        "netplan": bool(netplan_files(sysm)),
        "iface": iface,
        "driver": driver,
        "phy": phy,
        "bands": info["bands"],
        "modes": info["modes"],
        "concurrent": conc,
        "link": link,
        "wifi": wifi,
        "services": {u.removesuffix(".service"): a for u, a in active.items()},
        "packages": packages,
        "ap": {
            "method": method,
            "method_label": AP_METHOD_LABELS.get(method, ""),
            "supported": method is not None,
            "reason": reason,
            "configured": configured,
            "running": running,
            "iface": ap_dev["name"] if ap_dev else AP_IFACE,
            "ssid": ap_dev["ssid"] if ap_dev else None,
            "channel": ap_dev["channel"] if ap_dev else None,
            "freq": ap_dev["freq"] if ap_dev else None,
            "missing_packages": missing,
            "notes": notes,
        },
    }


def wifi_backend(sysm=None):
    """Only what the web UI needs to manage saved networks (cheaper than detect)."""
    sysm = sysm or System()
    ifaces = wifi_interfaces(sysm)
    iface = next((n for n in ifaces if n != AP_IFACE), None)
    units = ["NetworkManager.service", "systemd-networkd.service", "iwd.service",
             "connman.service", "dhcpcd.service"]
    if iface:
        units += [f"wpa_supplicant@{iface}.service", f"netplan-wpa-{iface}.service"]
    active = sysm.units_active(units)
    stack = detect_stack(sysm, iface, active)
    out = wifi_backend_for(sysm, stack, iface, active)
    out.update({"stack": stack, "iface": iface})
    return out


def shell_lines(caps):
    ap, wifi = caps["ap"], caps["wifi"]
    values = {
        "NET_STACK": caps["stack"],
        "NET_STACK_LABEL": caps["stack_label"],
        "NET_IFACE": caps["iface"] or "",
        "NET_WIFI_BACKEND": wifi["kind"],
        "NET_WIFI_STORE": wifi.get("store") or "",
        "NET_AP_METHOD": ap["method"] or "",
        "NET_AP_REASON": ap["reason"],
        "NET_AP_CHANNELS": str(caps["concurrent"]["channels"] or ""),
        "NET_BANDS": " ".join(b.split()[0] for b in caps["bands"]),
    }
    return "".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--shell", action="store_true", help="print NET_*=value lines for eval")
    args = p.parse_args(argv)
    caps = detect()
    if args.shell:
        sys.stdout.write(shell_lines(caps))
    else:
        print(json.dumps(caps, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
