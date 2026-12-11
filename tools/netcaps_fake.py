"""Pretend boards for run/netcaps.py, for tools/dev_webui.py and the tests.

    FakeSystem(SCENARIOS["netplan"])   a Radxa ZERO 3 on Armbian (netplan,
                                       systemd-networkd), no access point yet

Each scenario gives the files that exist (path -> text), the commands'
output (argv tuple -> stdout, None = fails), the active units and the
installed tools."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run"))
import netcaps  # noqa: E402

PHY_MULTI = """Wiphy phy0
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * P2P-client
\t\t * P2P-GO
\t\t * P2P-device
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412.0 MHz [1] (20.0 dBm)
\t\t\t* 2437.0 MHz [6] (20.0 dBm)
\t\t\t* 2484.0 MHz [14] (disabled)
\tBand 2:
\t\tFrequencies:
\t\t\t* 5180.0 MHz [36] (20.0 dBm)
\t\t\t* 5240.0 MHz [48] (20.0 dBm)
\tvalid interface combinations:
\t\t * #{ managed, mesh point } <= 1, #{ AP } <= 1, #{ P2P-client, P2P-GO } <= 1, #{ P2P-device } <= 1,
\t\t   total <= 4, #channels <= 3
\tDevice supports TX status socket option.
"""

# a Raspberry Pi Zero W style chip: 2.4 GHz only, AP and client on one channel
PHY_SINGLE = """Wiphy phy0
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
\t\t\t* 2462 MHz [11] (20.0 dBm)
\tvalid interface combinations:
\t\t * #{ managed } <= 1, #{ P2P-device } <= 1, #{ P2P-client, P2P-GO } <= 1,
\t\t   total <= 3, #channels <= 2
\t\t * #{ managed } <= 1, #{ AP } <= 1, #{ P2P-device } <= 1,
\t\t   total <= 3, #channels <= 1
"""

PHY_NO_AP = """Wiphy phy0
\tSupported interface modes:
\t\t * managed
\t\t * monitor
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
\tvalid interface combinations:
\t\t * #{ managed } <= 1,
\t\t   total <= 1, #channels <= 1
"""

IW_DEV_CLIENT = """phy#0
\tUnnamed/non-netdev interface
\t\twdev 0x2
\t\taddr cc:c8:37:e3:f6:28
\t\ttype P2P-device
\tInterface wlan0
\t\tifindex 3
\t\twdev 0x1
\t\taddr cc:c8:37:e3:f6:29
\t\tssid adrift
\t\ttype managed
\t\tchannel 48 (5240 MHz), width: 80 MHz, center1: 5210 MHz
"""

IW_DEV_WITH_AP = """phy#0
\tInterface ap0
\t\tifindex 4
\t\twdev 0x3
\t\taddr ce:c8:37:e3:f6:29
\t\tssid dashcam
\t\ttype AP
\t\tchannel 6 (2437 MHz), width: 20 MHz, center1: 2437 MHz
\tInterface wlan0
\t\tifindex 3
\t\twdev 0x1
\t\taddr b8:27:eb:00:00:01
\t\tssid HomeNet
\t\ttype managed
\t\tchannel 6 (2437 MHz), width: 20 MHz, center1: 2437 MHz
"""

LINK_5GHZ = "Connected to aa:bb:cc:dd:ee:ff (on wlan0)\n\tSSID: adrift\n\tfreq: 5240.0\n"
LINK_2GHZ = "Connected to aa:bb:cc:dd:ee:ff (on wlan0)\n\tSSID: HomeNet\n\tfreq: 2437\n"

WIFI = {"/sys/class/net/wlan0/wireless": ""}

SCENARIOS = {
    "netplan": {
        "files": {**WIFI,
                  "/etc/netplan/10-dhcp-all-interfaces.yaml": "network:\n  version: 2\n  renderer: networkd\n",
                  "/etc/netplan/30-wifis-dhcp.yaml": "network:\n  wifis:\n    wlan0:\n      dhcp4: true\n"
                                                     "      access-points:\n        adrift:\n"
                                                     "          password: secret123\n",
                  "/etc/netplan/armbian.yaml": "network:\n  version: 2\n"},
        "run": {("iw", "dev"): IW_DEV_CLIENT, ("iw", "phy", "phy0", "info"): PHY_MULTI,
                ("iw", "dev", "wlan0", "link"): LINK_5GHZ},
        "active": {"systemd-networkd.service", "systemd-resolved.service", "wpa_supplicant.service",
                   "netplan-wpa-wlan0.service"},
        "tools": {"iw", "wpa_supplicant", "netplan", "systemctl", "wpa_cli", "networkctl"},
        "driver": "aic8800_fdrv",
    },
    "networkmanager": {
        "files": {**WIFI},
        "run": {("iw", "dev"): IW_DEV_WITH_AP, ("iw", "phy", "phy0", "info"): PHY_SINGLE,
                ("iw", "dev", "wlan0", "link"): LINK_2GHZ,
                ("nmcli", "-t", "-f", "NAME", "connection", "show"): "preconfigured\nDASHCAM_USB_AP\n"},
        "active": {"NetworkManager.service", "wpa_supplicant.service"},
        "tools": {"iw", "wpa_supplicant", "nmcli", "systemctl"},
        "driver": "brcmfmac",
    },
    "networkd": {
        "files": {**WIFI, "/etc/wpa_supplicant/wpa_supplicant-wlan0.conf": "network={\n\tssid=\"HomeNet\"\n}\n",
                  "/etc/hostapd/dashcam-usb-ap.conf": "ssid=dashcam\n",
                  "/etc/systemd/system/dashcam-usb-ap.service": "[Unit]\n"},
        "run": {("iw", "dev"): IW_DEV_CLIENT.replace("adrift", "HomeNet"),
                ("iw", "phy", "phy0", "info"): PHY_MULTI, ("iw", "dev", "wlan0", "link"): LINK_2GHZ},
        "active": {"systemd-networkd.service", "wpa_supplicant@wlan0.service"},
        "tools": {"iw", "wpa_supplicant", "hostapd", "systemctl"},
        "driver": "brcmfmac",
    },
    "dhcpcd": {
        "files": {**WIFI, "/etc/wpa_supplicant/wpa_supplicant.conf": "network={\n\tssid=\"HomeNet\"\n}\n"},
        "run": {("iw", "dev"): IW_DEV_CLIENT.replace("adrift", "HomeNet"),
                ("iw", "phy", "phy0", "info"): PHY_SINGLE, ("iw", "dev", "wlan0", "link"): LINK_2GHZ},
        "active": {"dhcpcd.service", "wpa_supplicant.service"},
        "tools": {"iw", "wpa_supplicant", "dhcpcd", "systemctl"},
        "driver": "brcmfmac",
    },
    "ifupdown": {
        "files": {**WIFI, "/etc/wpa_supplicant/wpa_supplicant.conf": "network={\n\tssid=\"HomeNet\"\n}\n",
                  "/etc/network/interfaces": "auto wlan0\nallow-hotplug wlan0\niface wlan0 inet manual\n"},
        "run": {("iw", "dev"): IW_DEV_CLIENT, ("iw", "phy", "phy0", "info"): PHY_SINGLE},
        "active": set(),
        "tools": {"iw", "wpa_supplicant", "systemctl"},
        "driver": "brcmfmac",
    },
    "iwd": {
        "files": {**WIFI},
        "run": {("iw", "dev"): IW_DEV_CLIENT, ("iw", "phy", "phy0", "info"): PHY_MULTI,
                ("iw", "dev", "wlan0", "link"): LINK_5GHZ},
        "active": {"iwd.service", "systemd-networkd.service"},
        "tools": {"iw", "iwctl", "systemctl"},
        "driver": "iwlwifi",
    },
    "no-ap-chip": {
        "files": {**WIFI},
        "run": {("iw", "dev"): IW_DEV_CLIENT, ("iw", "phy", "phy0", "info"): PHY_NO_AP},
        "active": {"NetworkManager.service"},
        "tools": {"iw", "nmcli", "systemctl"},
        "driver": "rtl8xxxu",
    },
    "no-wifi": {
        "files": {},
        "run": {},
        "active": {"systemd-networkd.service"},
        "tools": {"systemctl"},
        "driver": None,
    },
}


class FakeSystem(netcaps.System):
    def __init__(self, scenario):
        super().__init__()
        self.s = scenario

    def exists(self, p):
        return p in self.s["files"] or any(f.startswith(p.rstrip("/") + "/") for f in self.s["files"])

    def read(self, p):
        return self.s["files"].get(p, "")

    def glob(self, pattern):
        import fnmatch
        return sorted(f for f in self.s["files"] if fnmatch.fnmatch(f, pattern))

    def listdir(self, p):
        prefix = p.rstrip("/") + "/"
        return sorted({f[len(prefix):].split("/")[0] for f in self.s["files"] if f.startswith(prefix)})

    def driver(self, iface):
        return self.s.get("driver")

    def which(self, name):
        return f"/usr/sbin/{name}" if name in self.s["tools"] else None

    def run(self, argv, timeout=10):
        return self.s["run"].get(tuple(argv))

    def units_active(self, units):
        return {u: u in self.s["active"] for u in units}
