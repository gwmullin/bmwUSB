# Installing Dashcam USB on a Radxa Zero 3W

The Radxa Zero 3W (RK3566) isn't a Raspberry Pi, so it uses the generic
installer ([setup/generic/install.sh](../setup/generic/install.sh)) rather
than a prebuilt Pi image.

## 1. Base OS

Use a Radxa OS image with the **Rockchip vendor kernel**. The vendor kernel
provides `/dev/mpp_service` and `/dev/rga`, which the hardware H.265 encoder
path needs. Mainline kernels use different video drivers that MPP can't use,
so composites would fall back to the very slow software encoder (and are
skipped by default).

The installer needs at least 32 GB of unpartitioned space after the root
partition. If there isn't, it will try to shrink the root filesystem, which
only works when root is the last partition.

## 2. Run the generic installer

```bash
sudo -i
curl -s https://raw.githubusercontent.com/gwmullin/bmwUSB/main-dev/setup/generic/install.sh | bash
```

If the installer has to shrink the root filesystem it reboots and runs again
by itself; wait until it prints the "To continue Dashcam USB setup" box.

## 3. Configure and run setup

Fill in `/dashcam-usb/dashcam-usb_setup_variables.conf` (the installer puts
the [sample](../pi-gen-sources/00-dashcam-usb-tweaks/files/dashcam-usb_setup_variables.conf.sample)
there; it documents the `BMW_*` settings), then run `/etc/rc.local`. Setup
reboots a few times; progress is in
`/dashcam-usb/dashcam-usb-headless-setup.log`.

Setup downloads from `gwmullin/bmwUSB`'s `main-dev` branch. To install
something else, set these in the config file:

```bash
export REPO=gwmullin
export REPO_NAME=bmwUSB
export BRANCH=main-dev
```

## 4. Hardware video encoding

Setup installs the distro `ffmpeg`, which has no Rockchip support. Build
ffmpeg-rockchip on the board (takes a while):

```bash
/root/bin/remountfs_rw
```

```bash
tools/install-ffmpeg-rockchip.sh
```

The script isn't installed to `/root/bin`; copy it over or run it from a
checkout. The root filesystem is read-only after setup, which is why
`remountfs_rw` comes first; reboot when done. Then check:

```bash
/root/bin/bmwcam.py doctor
```

`doctor` should report `accel: rkmpp` and a benchmark speed above 1x
realtime.

## 5. Wi-Fi and the access point

Armbian runs its network with netplan and systemd-networkd, not
NetworkManager. Setup recognizes this. With `AP_SSID` and `AP_PASS` set, it
builds the access point with hostapd on `ap0`, and the web UI keeps saved
Wi-Fi networks in `/etc/netplan/60-dashcam-usb-wifi.yaml`. Settings › Network
shows what was found, and whether the access point is running. See
[Networking.md](Networking.md).

## 6. Verify

* Plug the board into the car, record something, and check that
  `/mutable/TeslaCam/BMWClips/<type>/<date>/` appears after the next
  snapshot.
* At home, watch `/mutable/archiveloop.log` for "Building BMW composites..."
  and the upload.
* To find out how the car writes files (for near-realtime encoding work),
  see the probe section of [BMW.md](BMW.md).
