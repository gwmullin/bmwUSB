#!/usr/bin/env python3
"""Tests for run/netcaps.py (what network software and Wi-Fi chip a board has)
and setup/pi/configure-ap.sh (which builds the access point from that).
Run: python3 tests/test_netcaps.py

Detection runs on the pretend boards in tools/netcaps_fake.py. configure-ap.sh
runs in a scratch directory: its /etc and /root/bin paths are rewritten to
point there, and apt-get, systemctl, iw, nmcli and networkctl are stubs that
log their arguments."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "run"))
sys.path.insert(0, os.path.join(REPO, "tools"))
import netcaps  # noqa: E402
import netcaps_fake as fake  # noqa: E402

CONFIGURE_AP = os.path.join(REPO, "setup", "pi", "configure-ap.sh")
AP_RUNNER = os.path.join(REPO, "run", "dashcam-usb-ap")


def detect(name):
    return netcaps.detect(fake.FakeSystem(fake.SCENARIOS[name]))


class ParseTest(unittest.TestCase):
    def test_phy_info(self):
        info = netcaps.parse_phy_info(fake.PHY_MULTI)
        self.assertIn("AP", info["modes"])
        self.assertEqual(info["bands"], ["2.4 GHz", "5 GHz"])
        self.assertEqual(netcaps.concurrency(info["combinations"]), {"supported": True, "channels": 3})

    def test_single_channel_chip(self):
        info = netcaps.parse_phy_info(fake.PHY_SINGLE)
        self.assertEqual(info["bands"], ["2.4 GHz"])
        # the first combination has no AP; the second allows one on the same channel
        self.assertEqual(len(info["combinations"]), 2)
        self.assertEqual(netcaps.concurrency(info["combinations"]), {"supported": True, "channels": 1})

    def test_no_concurrency(self):
        combos = netcaps.parse_phy_info(fake.PHY_NO_AP)["combinations"]
        self.assertEqual(netcaps.concurrency(combos)["supported"], False)
        self.assertEqual(netcaps.concurrency([])["supported"], None)
        # managed and AP in one group: needs room for two
        shared = netcaps.parse_combinations(
            "\tvalid interface combinations:\n\t\t * #{ managed, AP } <= 1,\n\t\t   total <= 1, #channels <= 1\n")
        self.assertEqual(netcaps.concurrency(shared)["supported"], False)
        shared = netcaps.parse_combinations(
            "\tvalid interface combinations:\n\t\t * #{ managed, AP } <= 2,\n\t\t   total <= 2, #channels <= 1\n")
        self.assertEqual(netcaps.concurrency(shared), {"supported": True, "channels": 1})

    def test_iw_dev(self):
        devs = netcaps.parse_iw_dev(fake.IW_DEV_WITH_AP)
        self.assertEqual([(d["name"], d["type"], d["ssid"], d["channel"], d["freq"]) for d in devs],
                         [("ap0", "AP", "dashcam", 6, 2437), ("wlan0", "managed", "HomeNet", 6, 2437)])
        devs = netcaps.parse_iw_dev(fake.IW_DEV_CLIENT)
        self.assertEqual([d["name"] for d in devs], ["wlan0"])        # not the P2P device
        self.assertEqual(devs[0]["phy"], "phy0")

    def test_iw_link(self):
        self.assertEqual(netcaps.parse_iw_link(fake.LINK_5GHZ), {"ssid": "adrift", "freq": 5240})
        self.assertIsNone(netcaps.parse_iw_link("Not connected.\n"))
        self.assertIsNone(netcaps.parse_iw_link(None))

    def test_channels(self):
        self.assertEqual(netcaps.freq_to_channel(2412), 1)
        self.assertEqual(netcaps.freq_to_channel(2484), 14)
        self.assertEqual(netcaps.freq_to_channel(5240), 48)
        self.assertEqual(netcaps.freq_to_channel(5955), 1)
        self.assertIsNone(netcaps.freq_to_channel(None))
        self.assertEqual(netcaps.band_of(5745), "5 GHz")


class DetectTest(unittest.TestCase):
    def test_radxa_on_armbian(self):
        c = detect("netplan")
        self.assertEqual(c["stack"], "netplan-networkd")
        self.assertEqual((c["iface"], c["driver"], c["phy"]), ("wlan0", "aic8800_fdrv", "phy0"))
        self.assertEqual(c["link"], {"ssid": "adrift", "freq": 5240, "channel": 48, "band": "5 GHz"})
        self.assertEqual(c["wifi"]["kind"], "netplan")
        self.assertEqual(c["wifi"]["store"], netcaps.NETPLAN_WIFI_FILE)
        ap = c["ap"]
        self.assertEqual(ap["method"], "hostapd-networkd")
        self.assertTrue(ap["supported"])
        self.assertFalse(ap["configured"])
        self.assertFalse(ap["running"])
        self.assertEqual(ap["missing_packages"], ["hostapd"])

    def test_networkmanager_with_ap_running(self):
        c = detect("networkmanager")
        self.assertEqual(c["stack"], "networkmanager")
        ap = c["ap"]
        self.assertEqual((ap["method"], ap["configured"], ap["running"]), ("networkmanager", True, True))
        self.assertEqual((ap["ssid"], ap["channel"]), ("dashcam", 6))
        self.assertTrue(any("same channel" in n for n in ap["notes"]))

    def test_every_stack(self):
        expect = {
            "netplan": ("netplan-networkd", "netplan", "hostapd-networkd"),
            "networkmanager": ("networkmanager", "networkmanager", "networkmanager"),
            "networkd": ("networkd", "wpa_supplicant", "hostapd-networkd"),
            "dhcpcd": ("dhcpcd", "wpa_supplicant", "hostapd-dnsmasq"),
            "ifupdown": ("ifupdown", "wpa_supplicant", "hostapd-dnsmasq"),
            "iwd": ("iwd", "iwd", None),
            "no-ap-chip": ("networkmanager", "networkmanager", None),
            "no-wifi": ("networkd", "none", None),
        }
        self.assertEqual(set(expect), set(fake.SCENARIOS))
        for name, (stack, wifi, method) in expect.items():
            with self.subTest(name):
                c = detect(name)
                self.assertEqual((c["stack"], c["wifi"]["kind"], c["ap"]["method"]), (stack, wifi, method))
                self.assertEqual(c["ap"]["supported"], method is not None)
                if method is None:
                    self.assertTrue(c["ap"]["reason"])

    def test_networkd_store_and_configured(self):
        c = detect("networkd")
        self.assertEqual(c["wifi"]["store"], "/etc/wpa_supplicant/wpa_supplicant-wlan0.conf")
        self.assertTrue(c["ap"]["configured"])
        self.assertFalse(c["ap"]["running"])

    def test_reasons(self):
        self.assertIn("iwd", detect("iwd")["ap"]["reason"])
        self.assertIn("can't act as an access point", detect("no-ap-chip")["ap"]["reason"])
        self.assertIn("no Wi-Fi interface", detect("no-wifi")["ap"]["reason"])

    def test_netplan_with_networkmanager_renderer(self):
        s = dict(fake.SCENARIOS["networkmanager"])
        s["files"] = {**s["files"], "/etc/netplan/90-NM.yaml": "network:\n  renderer: NetworkManager\n"}
        c = netcaps.detect(fake.FakeSystem(s))
        self.assertEqual(c["stack"], "networkmanager")
        self.assertIn("netplan", c["stack_label"])

    def test_wifi_backend_matches_detect(self):
        for name, s in fake.SCENARIOS.items():
            with self.subTest(name):
                b = netcaps.wifi_backend(fake.FakeSystem(s))
                self.assertEqual(b["kind"], detect(name)["wifi"]["kind"])

    def test_shell_lines(self):
        out = netcaps.shell_lines(detect("iwd"))
        r = subprocess.run(["bash", "-c", out + 'printf "%s|%s|%s|%s" "$NET_STACK" "$NET_AP_METHOD" '
                                                  '"$NET_IFACE" "$NET_AP_REASON"'],
                           capture_output=True, text=True, check=True)
        stack, method, iface, reason = r.stdout.split("|")
        self.assertEqual((stack, method, iface), ("iwd", "", "wlan0"))
        self.assertIn("can't share it", reason)      # quotes in the text survive


STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0") $*" in
  "systemctl --quiet is-active"*) exit 1 ;;
  "nmcli -t -f NAME c show") printf 'DASHCAM_USB_AP\\n' ;;
  "nmcli -t -f TYPE,DEVICE c show --active") printf '802-11-wireless:wlan0\\n' ;;
esac
exit 0
"""


class ConfigureApTest(unittest.TestCase):
    """configure-ap.sh in a scratch directory."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        d = self.dir
        for sub in ("etc/hostapd", "etc/systemd/system", "etc/network/if-up.d", "root/bin", "bin", "sys"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        with open(CONFIGURE_AP) as fh:
            script = fh.read()
        script = script.replace("/etc/", f"{d}/etc/").replace("/root/bin/", f"{d}/root/bin/")
        self.script = os.path.join(d, "configure-ap.sh")
        with open(self.script, "w") as fh:
            fh.write(script)
        os.chmod(self.script, 0o755)
        shutil.copy(AP_RUNNER, os.path.join(d, "root/bin/dashcam-usb-ap"))
        for cmd in ("apt-get", "systemctl", "networkctl", "iw", "nmcli", "ip"):
            p = os.path.join(d, "bin", cmd)
            with open(p, "w") as fh:
                fh.write(STUB)
            os.chmod(p, 0o755)
        self.log = os.path.join(d, "stub.log")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def run_script(self, method, iface="wlan0", **env):
        # stands in for netcaps.py next to the script
        with open(os.path.join(self.dir, "netcaps.py"), "w") as fh:
            fh.write("print(\"NET_STACK=test\\nNET_STACK_LABEL='test stack'\\n"
                     f"NET_IFACE={iface}\\nNET_AP_METHOD={method}\\n"
                     "NET_AP_REASON='iwd won'\\\\''t share'\")\n")
        e = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "STUB_LOG": self.log,
             "AP_SSID": "dashcam", "AP_PASS": "0000055555"}
        e.update(env)
        r = subprocess.run([self.script], capture_output=True, text=True, env=e)
        log = self.read("stub.log") if os.path.exists(self.log) else ""
        return r, log

    def read(self, rel):
        with open(os.path.join(self.dir, rel)) as fh:
            return fh.read()

    def test_hostapd_networkd(self):
        r, log = self.run_script("hostapd-networkd", AP_IP="192.168.77.1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("network software: test stack; Wi-Fi interface: wlan0", r.stdout)
        conf = self.read("etc/hostapd/dashcam-usb-ap.conf")
        self.assertIn("ssid=dashcam\n", conf)
        self.assertIn("wpa_passphrase=0000055555\n", conf)
        self.assertNotIn("channel=", conf)                        # chosen when it starts
        self.assertEqual(os.stat(os.path.join(self.dir, "etc/hostapd/dashcam-usb-ap.conf")).st_mode & 0o777,
                         0o600)
        unit = self.read("etc/systemd/system/dashcam-usb-ap.service")
        self.assertIn("BindsTo=sys-subsystem-net-devices-wlan0.device", unit)
        self.assertIn(f"ExecStart={self.dir}/root/bin/dashcam-usb-ap start wlan0", unit)
        net = self.read("etc/systemd/network/05-dashcam-usb-ap.network")
        self.assertIn("Name=ap0", net)
        self.assertIn("Address=192.168.77.1/24", net)
        self.assertIn("DHCPServer=yes", net)
        # systemd 256+ holds the DHCP server back until it can save leases,
        # which the read-only root never allows
        self.assertIn("PersistLeases=no", net)
        self.assertIn("apt-get -y install hostapd iw", log)
        self.assertIn("systemctl enable dashcam-usb-ap.service", log)
        self.assertIn("systemctl restart dashcam-usb-ap.service", log)
        self.assertIn("AP configured and running", r.stdout)

        # cleared AP_SSID takes it down again
        r, log = self.run_script("hostapd-networkd", AP_SSID="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "etc/systemd/system/dashcam-usb-ap.service")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "etc/hostapd/dashcam-usb-ap.conf")))
        self.assertIn("systemctl disable --now dashcam-usb-ap.service", log)
        self.assertIn("removed the access point", r.stdout)

    def test_networkmanager(self):
        r, log = self.run_script("networkmanager")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nmcli con add type wifi ifname ap0 mode ap con-name DASHCAM_USB_AP ssid dashcam", log)
        self.assertIn("nmcli con modify DASHCAM_USB_AP 802-11-wireless-security.psk 0000055555", log)
        self.assertIn("nmcli con modify DASHCAM_USB_AP ipv4.addr 192.168.66.1/24", log)
        self.assertIn("nmcli con up DASHCAM_USB_AP", self.read("etc/network/if-up.d/dashcam-usb-ap"))
        r, log = self.run_script("networkmanager", AP_SSID="")
        self.assertIn("nmcli con delete DASHCAM_USB_AP", log)

    def test_unsupported_is_reported_not_fatal(self):
        r, log = self.run_script("")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("WARNING: can't set up the access point here: iwd won't share", r.stdout)
        self.assertNotIn("apt-get", log)

    def test_bad_password(self):
        r, _ = self.run_script("hostapd-networkd", AP_PASS="password")
        self.assertEqual(r.returncode, 1)
        self.assertIn("AP_PASS not set", r.stdout)
        r, _ = self.run_script("hostapd-networkd", AP_PASS="short")
        self.assertEqual(r.returncode, 1)

    def test_no_ap_wanted_and_nothing_to_remove(self):
        r, log = self.run_script("hostapd-networkd", AP_SSID="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("removed", r.stdout)
        self.assertNotIn("disable", log)


class ApRunnerChannelTest(unittest.TestCase):
    """dashcam-usb-ap's channel choice, with iw stubbed."""

    def choose(self, link, country="US", override=None):
        d = tempfile.mkdtemp()
        try:
            iw = os.path.join(d, "iw")
            with open(iw, "w") as fh:
                fh.write("#!/bin/bash\n"
                         f'if [ "$1 $2" = "reg get" ]; then echo "country {country}: DFS-FCC"; exit 0; fi\n'
                         f'if [ "$3" = "link" ]; then printf "%b" "{link}"; fi\n')
            os.chmod(iw, 0o755)
            env = {"PATH": d + ":" + os.environ["PATH"]}
            if override:
                env["AP_CHANNEL"] = override
            # source the functions only (the case at the end needs an argument)
            r = subprocess.run(["bash", "-c", f'source <(sed "/^case /,\\$d" {AP_RUNNER}); choose_channel wlan0'],
                               capture_output=True, text=True, env=env)
            return r.stdout.strip()
        finally:
            shutil.rmtree(d)

    def test_follows_the_connection(self):
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 2437\\n"), "g 6")
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 2462.0\\n"), "g 11")
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 5240\\n"), "a 48")

    def test_falls_back_to_channel_6(self):
        self.assertEqual(self.choose("Not connected.\\n"), "g 6")
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 5500\\n"), "g 6")     # radar channel 100
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 5240\\n", country="00"), "g 6")

    def test_override(self):
        self.assertEqual(self.choose("Connected to x\\n\\tfreq: 5240\\n", override="1"), "g 1")
        self.assertEqual(self.choose("Not connected.\\n", override="36"), "a 36")


class ApRunnerAddressTest(unittest.TestCase):
    """dashcam-usb-ap keeps the driver's address for ap0 unless it's the Wi-Fi interface's."""

    def address(self, wlan_mac, ap_mac):
        r = subprocess.run(["bash", "-c", f'source <(sed "/^case /,\\$d" {AP_RUNNER}); ap_address "$1" "$2"',
                            "-", wlan_mac, ap_mac], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_keeps_the_drivers_own_address(self):
        # AIC8800 (Radxa ZERO 3W): the driver gives ap0 its own address, and
        # changing it stops clients' traffic reaching ap0
        self.assertEqual(self.address("cc:c8:37:e3:f6:29", "cc:c8:37:e3:f6:2b"), "")

    def test_shared_address_gets_a_local_one(self):
        self.assertEqual(self.address("b8:27:eb:12:34:56", "B8:27:EB:12:34:56"), "ba:27:eb:12:34:56")

    def test_unknown_addresses(self):
        self.assertEqual(self.address("", ""), "")


if __name__ == "__main__":
    unittest.main()
