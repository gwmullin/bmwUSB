# Wi-Fi and the access point on different boards

Boards run different network software depending on their OS image. Setup and
the web UI find out which one a board uses with `run/netcaps.py`, then keep
saved Wi-Fi networks and build the access point the way that software
expects. The web UI shows what was found under **Settings › Network › This
board's network**, and the access point's state under **Access point ›
Status**. On the board you can run the check yourself:

```bash
sudo /root/bin/netcaps.py           # JSON
sudo /root/bin/netcaps.py --shell   # the NET_* lines setup uses
```

## What's supported

| Network software | Typical image | Saved Wi-Fi networks | Access point |
|---|---|---|---|
| NetworkManager | Raspberry Pi OS Bookworm and later, desktop images, Armbian with NetworkManager | NetworkManager profiles | A NetworkManager connection on `ap0` |
| netplan + systemd-networkd | Armbian and Ubuntu server images (e.g. Radxa ZERO 3) | `/etc/netplan/60-dashcam-usb-wifi.yaml` | hostapd on `ap0`, addresses from systemd-networkd |
| systemd-networkd + `wpa_supplicant@wlan0` | Hand-built Debian | `/etc/wpa_supplicant/wpa_supplicant-wlan0.conf` | hostapd on `ap0`, addresses from systemd-networkd |
| dhcpcd + wpa_supplicant | Raspberry Pi OS Bullseye and earlier | `/etc/wpa_supplicant/wpa_supplicant.conf` | hostapd and dnsmasq on `ap0`, through ifupdown |
| ifupdown + wpa_supplicant | Older Debian | `/etc/wpa_supplicant/wpa_supplicant.conf` | hostapd and dnsmasq on `ap0`, through ifupdown |
| iwd | Some minimal images | `/var/lib/iwd/` | Not supported: iwd takes over the whole Wi-Fi chip |
| ConnMan | Some embedded images | Not managed here (use `connmanctl`) | Not supported |

netplan configured with `renderer: NetworkManager` counts as NetworkManager.

The access point also needs a Wi-Fi chip that can act as an access point
while it stays connected to a network. `netcaps.py` reads this from
`iw phy`: the panel shows **Access point alongside Wi-Fi** as "Yes, on up to
N channels", "Yes, on the same channel", or "No". If the chip can't do it,
setup says so and skips the access point.

## The access point on netplan and networkd boards

When `AP_SSID` and `AP_PASS` are set, setup (`setup/pi/configure-ap.sh`):

* installs `hostapd` and `iw`,
* writes `/etc/hostapd/dashcam-usb-ap.conf` (name and password; readable only
  by root),
* writes `/etc/systemd/network/05-dashcam-usb-ap.network`. With it,
  systemd-networkd gives `ap0` the address `AP_IP` (default `192.168.66.1`)
  and hands out `.10`–`.254`. It sends no default route, so phones keep using
  their mobile data. It has `PersistLeases=no`: systemd 256 and later
  otherwise won't start the DHCP server until it can save leases under
  `/var/lib/systemd/network`, which the read-only root filesystem prevents,
* installs and starts `dashcam-usb-ap.service`, which runs
  `/root/bin/dashcam-usb-ap`.

When it starts, `dashcam-usb-ap` waits up to 15 seconds for the Wi-Fi
connection, then adds `ap0` and starts hostapd. The access point uses the
same channel as the Wi-Fi connection. With no connection, or on a 5 GHz
channel an access point can't use (radar channels, or no regulatory country
set), it uses channel 6. To fix the channel, put `AP_CHANNEL=11` (or any
channel) in `/etc/default/dashcam-usb-ap`.

If the access point doesn't come up:

```bash
systemctl status dashcam-usb-ap
journalctl -u dashcam-usb-ap
iw dev                      # ap0 should be listed as "type AP"
networkctl status ap0
```

If phones join but get no address (Android shows "Failed to obtain IP
address"; `networkctl status ap0` shows "Offered DHCP leases: none"), check
that the DHCP server is listening: `ss -ulpn | grep :67` should list
`systemd-networkd` on `ap0`. If it doesn't, check that
`05-dashcam-usb-ap.network` has `PersistLeases=no` (re-run setup to add it).
If it's listening, the clients' traffic isn't reaching `ap0`: check that `ap0` kept the address the
Wi-Fi driver gave it: `ip link show ap0` should show no `permaddr`, or a
`permaddr` the same as the address. `dashcam-usb-ap` only changes the
address when the driver gives `ap0` the same one as `wlan0`. On chips like
the AIC8800 (Radxa ZERO 3W), any other address stops traffic reaching
`ap0`.

## Turning the access point off

Clear the access point name in the web UI, save, and re-run setup. On
NetworkManager, netplan and networkd boards, setup then removes the access
point it built. On dhcpcd/ifupdown boards, setup leaves it in place.

## Saved networks on netplan boards

Networks added in the web UI go into
`/etc/netplan/60-dashcam-usb-wifi.yaml`, written as JSON (which netplan reads
like any YAML). netplan merges that file with the image's own files, so a
network set up when the image was flashed (Armbian's `30-wifis-dhcp.yaml`,
for example) stays where it is. After a change the page runs
`netplan generate` and asks wpa_supplicant to re-read its settings, so the
current connection isn't dropped. If wpa_supplicant can't be reached, it runs
`netplan apply`.

**Forget** removes a network from whichever netplan file has it. Editing the
image's own file needs `python3-yaml`; the old file is kept in
`/mutable/settings-backups/`.

## Tests

```
python3 tests/test_netcaps.py
```

These check detection on pretend boards (`tools/netcaps_fake.py`) for every
network software listed above. They also run `configure-ap.sh` in a scratch
directory with stubbed `apt-get`, `systemctl`, `iw` and `nmcli`, and check
how `dashcam-usb-ap` chooses a channel. To see the Network panel for a given
kind of board in the dev server:

```
python3 tools/dev_webui.py --netstack networkmanager   # or netplan, networkd, dhcpcd, ifupdown, iwd, no-ap-chip, no-wifi
```
