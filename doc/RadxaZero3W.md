# Installing bmwUSB on a Radxa Zero 3W

The Radxa Zero 3W (RK3566) isn't a Raspberry Pi, so it uses teslausb's
generic installer ([setup/generic/install.sh](../setup/generic/install.sh))
rather than the prebuilt Pi image. This page covers what's different when
installing this fork rather than upstream teslausb.

## 1. Base OS

Use a Radxa OS image with the **Rockchip vendor kernel**. The vendor kernel
provides `/dev/mpp_service` and `/dev/rga`, which the hardware H.265 encoder
path needs. Mainline kernels use different video drivers that MPP can't use,
so composites would fall back to the very slow software encoder (and are
skipped by default).

The installer needs at least 32 GB of unpartitioned space after the root
partition. If there isn't, it will try to shrink the root filesystem, which
only works when root is the last partition.

## 2. Point setup at this fork

Setup downloads its scripts from GitHub using three config variables. For
this fork, set all three in `teslausb_setup_variables.conf`:

```bash
export REPO=gwmullin
export REPO_NAME=bmwUSB
export BRANCH=main-dev
```

`REPO_NAME` only exists in this fork. Without it, setup looks for a
repository called `teslausb` under `REPO`.

## 3. Run the generic installer, then swap in this fork's rc.local

> **Known problem:** `setup/generic/install.sh` always downloads the
> **upstream** `rc.local` and config sample from `marcone/teslausb`. Upstream
> `rc.local` doesn't know about `REPO_NAME`, so it tries to fetch
> `github.com/gwmullin/teslausb/...`, which doesn't exist, and retries
> forever. See [CodeReview.md](CodeReview.md).

Until the installer is fixed, run it from this fork and replace `rc.local`
before continuing:

```bash
sudo -i
curl -s https://raw.githubusercontent.com/gwmullin/bmwUSB/main-dev/setup/generic/install.sh | bash
```

If the installer has to shrink the root filesystem it reboots and runs again
by itself; wait until it prints the "To continue teslausb setup" box. Then:

```bash
curl -o /etc/rc.local https://raw.githubusercontent.com/gwmullin/bmwUSB/main-dev/pi-gen-sources/00-teslausb-tweaks/files/rc.local
```

```bash
chmod a+x /etc/rc.local
```

Then fill in `/teslausb/teslausb_setup_variables.conf` (start from this
fork's
[sample](../pi-gen-sources/00-teslausb-tweaks/files/teslausb_setup_variables.conf.sample),
which documents the `BMW_*` settings; the installer drops the upstream sample
there), and run `/etc/rc.local`. Setup reboots a few times; progress is in
`/teslausb/teslausb-headless-setup.log`.

Once the fork's `setup-teslausb` has run, it keeps `/etc/rc.local` in sync
with the fork on its own.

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

## 5. Verify

* Plug the board into the car, record something, and check that
  `/mutable/TeslaCam/BMWClips/<type>/<date>/` appears after the next
  snapshot.
* At home, watch `/mutable/archiveloop.log` for "Building BMW composites..."
  and the upload.
* To find out how the car writes files (for near-realtime encoding work),
  see the probe section of [BMW.md](BMW.md).
