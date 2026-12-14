# How Dashcam USB works

Dashcam USB started as a fork of [teslausb](https://github.com/marcone/teslausb)
(see [Rename.md](Rename.md)) and adds support for the BMW Drive Recorder. A small Linux board (Raspberry Pi, or here a
Radxa Zero 3W) plugs into the car's USB port and pretends to be a USB drive.
The car records dashcam footage onto it. When the car gets home and the board
can reach your archive server over Wi-Fi, the board copies the footage off.

This page explains the moving parts: what each component is, which program
runs it, and why it exists. For BMW-specific details (file naming, the
multi-camera composites, the probe experiment) see [BMW.md](BMW.md).

- [The big picture](#the-big-picture)
- [Storage layout](#storage-layout)
- [Boot sequence](#boot-sequence)
- [Runtime: the archive loop](#runtime-the-archive-loop)
- [Component reference](#component-reference)
- [Configuration](#configuration)
- [Logs and troubleshooting](#logs-and-troubleshooting)
- [Repository map](#repository-map)
- [Development and testing](#development-and-testing)

## The big picture

```
                 USB (mass storage gadget)
  ┌──────────┐  ◄─────────────────────────►  ┌──────────────────────────────────────────┐
  │   Car    │   sees "DashcamUSB CAM" drive   │ Board                                    │
  └──────────┘                               │                                          │
                                             │  /backingfiles/cam_disk.bin  ◄── car     │
                                             │        │  writes here                    │
                                             │        │ cp --reflink (every ~58 min)    │
                                             │        ▼                                 │
                                             │  /backingfiles/snapshots/snap-NNNNNN/    │
                                             │        │ autofs mounts read-only         │
                                             │        ▼                                 │
                                             │  /mutable/TeslaCam/{SavedClips,          │
                                             │     SentryClips,RecentClips,BMWClips}    │
                                             │        │ symlinks into snapshots         │
                                             │        ▼                                 │
                                             │  archiveloop ── bmwcam.py (composites)   │
                                             │        │                                 │
                                             └────────┼─────────────────────────────────┘
                                                      │ Wi-Fi, when home
                                                      ▼
                                   archive: CIFS/SMB, NFS, rsync, or rclone (cloud)
```

The key ideas:

1. **The car's drive is a file.** `cam_disk.bin` is a disk image (one FAT32 or
   exFAT partition) on the board's SD card. The Linux USB gadget driver
   presents it to the car as a real drive.
2. **The board never mounts the image while the car is using it.** Two
   computers writing one FAT filesystem at once would corrupt it. Instead the
   board takes *copy-on-write snapshots* (`cp --reflink` on XFS). A snapshot
   costs almost no space or time, and the board can mount it read-only
   while the car keeps writing to the original.
3. **Snapshots are indexed with symlinks.** After each snapshot,
   `make_snapshot.sh` creates symlinks under `/mutable/TeslaCam/` pointing
   into it. Those links are both the archive work list and what the web UI
   shows.
4. **Archiving runs when the archive server is reachable.** `archiveloop`
   polls for the server. When the car comes home it takes a fresh snapshot,
   uploads everything new, records what was uploaded, then frees space.

## Storage layout

`setup-dashcam-usb` repartitions the boot disk (or a separate `DATA_DRIVE`) into:

| Mount | Filesystem | Purpose |
|---|---|---|
| `/` | ext4, **mounted read-only** | OS and scripts in `/root/bin`. Read-only so a power cut can't corrupt it. Use `remountfs_rw` to change it. |
| `/dashcam-usb` | symlink to `/boot/firmware` (or `/boot`) | Boot partition. Holds `dashcam-usb_setup_variables.conf` before setup, the setup log and marker files. |
| `/backingfiles` | XFS with `reflink=1` | Drive images and snapshots. Reflink support is what makes cheap snapshots possible. |
| `/mutable` | ext4, ~300 MB | Small writable area: `archiveloop.log`, the `TeslaCam` symlink tree, the "already archived" list, rclone/SSH config. |
| `/tmp`, `/var/log`, `/var/tmp`, `/var/spool` | tmpfs | Scratch space in RAM, so normal operation doesn't write to the root fs. |

Inside `/backingfiles`:

| Path | Contents |
|---|---|
| `cam_disk.bin` | The dashcam drive the car records to (`CAM_SIZE`). |
| `music_disk.bin`, `lightshow_disk.bin`, `boombox_disk.bin` | Optional extra drives (Tesla features), exposed as extra LUNs. |
| `snapshots/snap-NNNNNN/snap.bin` | Reflink snapshot of `cam_disk.bin`. `snap.bin.toc` lists its files; `mnt` links to the autofs mount point. |
| `bmw_composed/` | BMW multi-camera composites, kept after upload (`.uploaded` lists the uploaded ones). |
| `bmw_live/` | `bmwlive.py` spools: per-camera copies of recordings being composed live, deleted when done. |
| `bmwprobe/sessions/` | Output of `bmw_probe.py` runs. |

Inside `/mutable/TeslaCam` (all symlinks into snapshots):

```
RecentClips/<date>/...           every clip, by day
SavedClips/<event>/...           Tesla saved events
SentryClips/<event>/...          Tesla Sentry events
TeslaTrackMode/...               Tesla track mode laps
BMWClips/<type>/<date>/...       BMW Drive Recorder clips (Manual, ...)
```

## Boot sequence

1. **`/etc/rc.local`** (from `pi-gen-sources/00-dashcam-usb-tweaks/files/rc.local`)
   runs at every boot. On a fresh image it brings up Wi-Fi from the config
   file, downloads `setup-dashcam-usb` and runs it (headless setup). Once setup
   has finished it does nothing else.
2. **systemd mounts** `/backingfiles` and `/mutable`, which triggers
   **`dashcam-usb.service`** (created by `configure.sh`):
   `ExecStart=/bin/bash /root/bin/archiveloop`, `Restart=always`.
3. **autofs** mounts each snapshot on demand under
   `/tmp/snapshots/snap-NNNNNN` (map: `auto.dashcam-usb`), and the music,
   lightshow and boombox images under `/var/www/html/fs/` (map: `auto.www`).
4. **nginx + fcgiwrap** serve the web UI on port 80. The `cttseraser` FUSE
   filesystem mounts `/mutable/TeslaCam` at `/var/www/html/recordings`.

## Runtime: the archive loop

`/root/bin/archiveloop` is the main daemon. It takes a lock so only one copy
runs, reads the config through `envsetup.sh`, and starts background helpers:

| Helper (process name) | What it does |
|---|---|
| `snapshotloop` | Every `SNAPSHOT_INTERVAL` seconds (default 3480), calls `waitforidle` to wait for a gap in the car's writes, then `make_snapshot.sh`. Not started with `SNAPSHOT_MODE=archive`: snapshots are then taken just before each archive run and released after it (and leftovers at startup). |
| `freespacemanager` | Every 30 s, checks free space on `/backingfiles`. Below 10 GB + 3 % of the disk, runs `manage_free_space.sh`, which deletes the oldest snapshots, then BMW composites (uploaded ones first). |
| `logrotator` | Rotates the nginx logs every 30 minutes. |
| `wifichecker` | Watches `dmesg` for a Broadcom Wi-Fi firmware failure and reloads the driver. |
| `temperature_monitor` | Optional CPU temperature logging and alerts. |
| `boardstats.py run` | Samples CPU, temperatures, encoder load, iostat, memory and network every second for the Board tab's Live view and records their 5 s averages (`BOARD_STATS`, on by default). See [BoardStats.md](BoardStats.md). |
| `bmwlive.py run` | Composes BMW recordings while the car records them (`BMW_LIVE`, on by default with a hardware encoder). See [LiveTranscoding.md](LiveTranscoding.md). |
| `bmwobd.py run` | Logs OBD-II data from a dongle for the telemetry sidecars (`BMW_OBD`, on by default; idle until a dongle is set). See [Telemetry.md](Telemetry.md). |
| `bmw_probe.py run` | Optional (`BMW_PROBE=true`), see [BMW.md](BMW.md). |

Then the main sequence:

1. Run `fsck` on every drive image and delete files that fsck recovered and
   recordings under 100 KB (`clean_cam_mount boot`). With `BMW_DELETE_RAW=true`, raw BMW clips whose composite is done are deleted here too. The image is trimmed
   here only if the last trim was more than `CAM_TRIM_INTERVAL` seconds ago
   (default a day), so the car isn't kept waiting for it on every boot.
2. Present the drives to the car (`enable_gadget.sh`) as early as possible.
3. Take a snapshot (of a copy, so the car keeps the drive). If the archive is
   reachable right away, archive once before entering the loop.
4. **Loop forever:**
   1. Slow LED blink. Wait until `archive-is-reachable.sh` succeeds.
   2. Fast blink. Set the clock with NTP (the board has no RTC).
      `awake_start` keeps the car awake so it keeps powering USB.
   3. Wait `ARCHIVE_DELAY` seconds, then take a fresh snapshot.
   4. `archive_clips`:
      - `connect-archive.sh` (mounts CIFS/NFS shares; no-op for rsync/rclone).
      - Build the list of symlinks under `/mutable/TeslaCam` that match the
        enabled categories (`ARCHIVE_SAVEDCLIPS`, `ARCHIVE_SENTRYCLIPS`,
        `ARCHIVE_TRACKMODECLIPS`, `ARCHIVE_RECENTCLIPS`, `ARCHIVE_BMWCLIPS`).
      - Remove entries already in `/mutable/sentry_files_archived`, short
        recordings, and anything the optional `/root/bin/archive-filter`
        removes.
      - BMW clips: `bmwcam.py compose-list` holds back clips that aren't
        finished MP4s yet (for fragmented files: no `mfra`), together with the
        rest of their recording, so nothing is uploaded truncated. It then
        builds H.265 composites into `/backingfiles/bmw_composed/`, or picks
        up the ones `bmwlive.py` already made. They're uploaded through hard
        links, so they stay on the board afterwards.
      - Send a "starting" notification, then run `archive-clips.sh` with
        the file lists. Most backends delete each source as it's uploaded,
        so a missing symlink afterwards means "archived".
      - Append the archived files to `sentry_files_archived`, send a
        "finished" notification.
      - Copy music from the music share if configured (`copy-music.sh`).
      - `disconnect-archive.sh`.
   5. If the archive is still reachable and archiving succeeded, check the
      car's drive's free space in the newest snapshot. Only if it's 20 GB or
      less is the drive taken away from the car to delete the oldest clips
      until 20 GB is free, then `fstrim` the image. Otherwise the car keeps
      the drive throughout. (If no snapshot can be read, it cleans, but not
      within 5 minutes of the previous cleaning.)
   6. `awake_stop`, heartbeat blink, reconnect the drives to the car.
   7. Wait until the archive is **unreachable** (you drove away), then start
      over.

The web UI's **Sync** button and `force_sync.sh` create
`/tmp/archive_is_unreachable`, which makes the loop think you left and came
back, so it archives straight away.

### Status LED

| Pattern | Meaning |
|---|---|
| Slow blink (0.1 s on, 0.9 s off) | Idle, waiting for the archive server. |
| Fast blink | Archive reachable, archiving in progress. |
| Heartbeat (double blink) | Archiving done, waiting for the car to leave. |
| Steady flashes during setup | Setup progress (number of flashes = stage). |
| All LEDs strobing | Setup error, see `/dashcam-usb/dashcam-usb-headless-setup.log`. |

## Component reference

Everything under `run/` is installed to `/root/bin/` on the device.

### Core runtime

| Component | Program | Started by | Purpose |
|---|---|---|---|
| Archive daemon | `run/archiveloop` (bash) | `dashcam-usb.service` | Main loop described above: snapshots, archiving, cleanup, LEDs, background helpers. |
| Shared environment | `setup/pi/envsetup.sh` (sourced) | Every script | Loads `/root/dashcam-usb_setup_variables.conf`, maps old variable names to new ones, sets defaults, finds the status LED, detects the board (`isPi4`, `isRadxaZero`, ...), and provides `losetup_find_show`. |
| USB gadget on | `run/enable_gadget.sh` | archiveloop, web UI | Builds a configfs USB gadget named `dashcam-usb` with one mass-storage LUN per drive image (cam, music, lightshow, boombox) and binds it to the USB controller. |
| USB gadget off | `run/disable_gadget.sh` | archiveloop, web UI | Detaches and tears down that gadget so the board can safely fsck/mount the images. |
| Snapshot | `run/make_snapshot.sh` | archiveloop | `cp --reflink` of `cam_disk.bin`, optional fsck, write a `.toc`, discard it if identical to the last one, otherwise build the `/mutable/TeslaCam` symlinks (Tesla folders plus BMW clips by type and date). |
| Snapshot release | `run/release_snapshot.sh` | `manage_free_space.sh`, `make_snapshot.sh` | Unmounts and deletes a snapshot and removes the symlinks that pointed into it. |
| Free-space manager | `run/manage_free_space.sh` | archiveloop `freespacemanager` | Deletes the oldest snapshots (down to the newest one), then the oldest BMW composites, uploaded ones first, until free space reaches the reserve. |
| Idle detector | `run/waitforidle` | archiveloop `snapshotloop` | Watches the gadget's `file-storage` kernel thread write counter and waits (up to 90 s) for 5 s with no writes, so snapshots don't land mid-burst. |
| Snapshot automount map | `run/auto.dashcam-usb` (dash) | autofs | Returns mount options for `/tmp/snapshots/snap-*`: the image file, read-only, at the partition offset. |
| Extra-drive automount map | `run/auto.www` (dash) | autofs | Same for Music, LightShow and Boombox under `/var/www/html/fs/`, read-write (for the web file browser). |
| Mount helpers | `run/mountoptsforimage`, `run/mountimage` | autofs maps, `make_snapshot.sh` | Work out the filesystem type (vfat/exfat) and partition offset in an image and mount it. `mountimage` is also linked as `/sbin/mount.dashcam-usb`. |
| Root fs unlock | `run/remountfs_rw` | You, setup | Remounts `/` and `/dashcam-usb` read-write until the next reboot. |
| Force sync | `run/force_sync.sh` | You | Triggers an archive run now (see above). |

### Archive backends

`configure.sh` copies one backend's scripts into `/root/bin/` based on
`ARCHIVE_SYSTEM`. Each backend has the same five scripts:

| Script | Role |
|---|---|
| `verify-and-configure-archive.sh` | Run once at setup: checks credentials, installs packages, writes fstab entries or keys. |
| `archive-is-reachable.sh` | Exit 0 if the archive is reachable now (ping, port check, or SSH). |
| `connect-archive.sh` / `disconnect-archive.sh` | Mount/unmount the share around each archive run. |
| `archive-clips.sh` | Upload. Takes pairs of `<root dir> <file list>` and moves those files to the archive. |
| `copy-music.sh` (cifs, nfs only) | Copy music from a share onto `music_disk.bin`. |

| `ARCHIVE_SYSTEM` | Directory | Transport | Setup guide |
|---|---|---|---|
| `cifs` | `run/cifs_archive/` | SMB share mounted at `/mnt/archive`, copied with rsync. A watchdog kills the copy if the server goes away. | [SetupShare.md](SetupShare.md) |
| `nfs` | `run/nfs_archive/` | NFS share mounted at `/mnt/archive`. | [SetupShare.md](SetupShare.md) |
| `rsync` | `run/rsync_archive/` | `rsync -L --remove-source-files` over SSH to `RSYNC_USER@RSYNC_SERVER:RSYNC_PATH`. | [SetupRSync.md](SetupRSync.md) |
| `rclone` | `run/rclone_archive/` | `rclone move` to `RCLONE_DRIVE:RCLONE_PATH` (any rclone remote, e.g. Google Drive, S3). | [SetupRClone.md](SetupRClone.md) |
| `none` | `run/none_archive/` | No archiving. The board is just a Wi-Fi-accessible USB drive. | — |

### BMW Drive Recorder support

Full details in [BMW.md](BMW.md).

| Component | Program | Started by | Purpose |
|---|---|---|---|
| Clip tool | `run/bmwcam.py` (Python 3, stdlib only, needs ffmpeg/ffprobe) | archiveloop (`compose-list`), you | Finds BMW clips (`<date>_<time>_<type>_Camera_<pos>.mp4`), groups cameras of one recording into a clip set, and encodes each set into one H.265 video (2x2 grid / side by side / single). Picks Rockchip MPP+RGA hardware, MPP encode only, or libx265. Subcommands: `scan`, `inspect`, `compose`, `compose-list`, `weblist` (for the web viewer), `doctor`. |
| Live composer | `run/bmwlive.py` | archiveloop (`BMW_LIVE=true`, default) | Snapshots the cam image every 5 s, spools each camera's new fragments, and runs ffmpeg on them while the car is still recording, so composites are ready before the car gets home. See [LiveTranscoding.md](LiveTranscoding.md). |
| Write-pattern probe | `run/bmw_probe.py` | archiveloop if `BMW_PROBE=true`, or you | Snapshots the cam image every few seconds and logs how the car creates and grows files (MP4 box layout, growth, renames) plus USB gadget write rates. `analyze` writes a summary of the findings. Used to design near-realtime re-encoding. |
| Fake recorder | `tools/bmw_fake_recorder.py` | You (development) | Writes synthetic BMW clips progressively using different MP4 write strategies (`--mode car` behaves like the real car), to test the probe and bmwlive without the car. |
| Hardware ffmpeg build | `tools/install-ffmpeg-rockchip.sh` | You, once | Builds ffmpeg-rockchip (MPP + RGA) into `/usr/local` on RK3566 boards. |

The BMW path in a nutshell: `make_snapshot.sh` links clips into
`BMWClips/<type>/<date>/`, archiveloop includes them when
`ARCHIVE_BMWCLIPS=true` (default), `bmwcam.py compose-list` builds composites
that are uploaded to `BMWComposed/<type>/<date>/`, and raw clips are uploaded
too unless `BMW_ARCHIVE_RAW=false`.

### Keeping the car awake

Teslas cut USB power when they sleep, which would interrupt archiving.
`run/awake_start` runs when archiving starts and `run/awake_stop` when it
ends. Configure at most one method:

| Variable | Method |
|---|---|
| `TESLAFI_API_TOKEN` | TeslaFi API: turns Sentry Mode on during archiving. |
| `TESSIE_API_TOKEN` + `TESSIE_VIN` | Tessie API: periodic nudge or Sentry Mode. |
| `TESLA_BLE_VIN` | Bluetooth LE through Tesla's `tesla-control` binary (`/root/bin/tesla-control`, key in `/root/.ble/`). Pair from the web UI. |
| `KEEP_AWAKE_WEBHOOK_URL` | POSTs `{"awake_command": "start" | "nudge" | "stop"}` to your own webhook (e.g. Home Assistant). |

These are part of the optional Tesla integration. With a BMW, the car's USB power behaviour decides
how long the board has after the car is switched off.

`run/tesla_api.py` is a legacy Tesla owner-API client. Nothing installs or
calls it any more.

### Notifications

| Component | Program | Purpose |
|---|---|---|
| Dispatcher | `run/send-push-message` | Called by archiveloop and the temperature monitor with title, message and type (`start`, `finish`, ...). Sends to each enabled service: Signal, Pushover, Gotify, Discord, IFTTT, AWS SNS, webhook, Telegram, Matrix, Slack, ntfy, or a custom shell command. |
| SNS helper | `run/send_sns.py` | AWS SNS publish (boto3). |
| Matrix helper | `run/send_matrix.py` | Matrix room message (matrix-nio). |
| Board stats | `run/boardstats.py` | Samples the board's health every `BOARD_STATS_LIVE_INTERVAL` seconds into `/tmp/board_stats/live.json` and records their averages every `BOARD_STATS_INTERVAL` seconds into `/mutable/board_stats`; `cgi-bin/boardstats.sh` serves it to the Board tab. See [BoardStats.md](BoardStats.md). |
| Temperature monitor | `run/temperature_monitor` | Logs CPU temperature and sends a warning/caution when it crosses `TEMPERATURE_WARNING`/`TEMPERATURE_CAUTION`. |

Set-up: [ConfigureNotificationsForArchive.md](ConfigureNotificationsForArchive.md).

### Web UI

| Component | Program | Purpose |
|---|---|---|
| Web server | nginx, config `www/dashcam-usb.nginx` | Serves `/var/www/html` on port 80, plus `/BMWComposed/` and `/recordings/BMWComposed/` from `/backingfiles/bmw_composed/` (composites kept on the board). Optional basic auth when `WEB_USERNAME`/`WEB_PASSWORD` are set. |
| Static UI | `www/html/` (`index.html`, `filebrowser.js`, ...) plus the prebuilt viewer downloaded from teslausb-webui into `/var/www/html/new` | Video viewer (Tesla clips, plus a BMW menu, see [BMW.md](BMW.md#web-viewer)), file browser for the music/lightshow/boombox drives, logs, diagnostics, settings. The optional `/new` UI comes from upstream and doesn't show BMW recordings. |
| Video FS | `www/cttseraser.cpp`, built to `/root/cttseraser` and mounted via `/sbin/mount.ctts` | Read-only FUSE view of `/mutable/TeslaCam` at `/var/www/html/recordings` that blanks the MP4 `ctts` box so the car's videos play correctly in browsers. |
| CGI scripts | `www/html/cgi-bin/*.sh` via fcgiwrap (run as `www-data` with passwordless sudo) | `status.sh` (JSON status), `videolist.sh` (Tesla clips), `bmwclips.sh` (BMW recordings as JSON, via `bmwcam.py weblist`), `config.sh`, `heartbeat.sh` (boot ID and uptime for the header's connection indicator, no sudo), `trigger_sync.sh`, `toggledrives.sh` (gadget on/off), `diagnose.sh`, `reboot.sh`; file operations `ls/cp/mv/rm/mkdir/upload/download/downloadzip.sh`; BLE `pairBLEkey.sh`, `checkBLEstatus.sh`; `randomdata.sh` (speed test). |

Logs are linked into the web root: `archiveloop.log`,
`dashcam-usb-headless-setup.log` and `diagnostics.txt`.

### Setup and installation

| Component | Program | Purpose |
|---|---|---|
| Image build | `pi-gen-sources/` (`prepare.sh`, `pi-gen-config`, `00-dashcam-usb-tweaks/`) | Plugs into Raspberry Pi's pi-gen to build a flashable image with the packages, `rc.local`, `run_once` hook and sample config already in place. See [pi-gen-sources/Readme.md](../pi-gen-sources/Readme.md). |
| First boot | `rc.local` | Connects Wi-Fi from the config, fetches `setup-dashcam-usb` from `REPO`/`REPO_NAME`/`BRANCH`, runs it, and strobes LEDs on failure. |
| Non-Pi prep | `setup/generic/install.sh` | Makes other Debian SBCs (Radxa, Rock Pi, ...) look enough like Raspberry Pi OS for the main installer, then installs `setup-dashcam-usb`. |
| Main installer | `setup/pi/setup-dashcam-usb` | Idempotent installer and maintenance tool. Downloads the repo tarball, enables the `dwc2` USB overlay, grows the root fs, partitions storage, creates the drive images, sets hostname/timezone, runs the `configure-*` scripts, makes the root fs read-only and marks setup done. Subcommands: `upgrade`, `diagnose`, `install <path>`. |
| Config check | `setup/pi/verify-configuration.sh` | Before anything changes, checks the board has a USB device controller (UDC), the kernel's XFS supports reflinks, and required variables are set. |
| Partitioning | `setup/pi/create-backingfiles-partition.sh` | Creates the XFS `backingfiles` and ext4 `mutable` partitions, adds fstab entries. |
| Drive images | `setup/pi/create-backingfiles.sh` | Creates `cam_disk.bin` and the optional music, lightshow and boombox images (sparse file, one partition, vfat or exfat). `CAM_SIZE` can be a size or a percentage. |
| Runtime install | `setup/pi/configure.sh` | Validates archive and notification settings, installs the chosen archive backend, BMW deps (python3, ffmpeg), keep-awake and notification scripts, and writes and enables `dashcam-usb.service`. |
| Optional services | `configure-samba.sh`, `configure-ap.sh`, `configure-web.sh`, `configure-automount.sh`, `configure-ssh.sh` | Samba share of the recordings (if `SAMBA_ENABLED`); Wi-Fi access point (if `AP_SSID` is set); nginx web UI (always); autofs maps (always); root SSH key (`SSH_ROOT_PUBLIC_KEY`) and optionally disabling password login. |
| Read-only root | `setup/pi/make-root-fs-readonly.sh` | Adds `ro` to cmdline and fstab, moves `/tmp`, logs and spool to tmpfs, disables swap and services that write to disk. |
| One-off migrations | `setup/pi/once/*` | Run once per install (tracked by checksum in `/mutable/once/`), e.g. `clean_sentry_files_archived`. |

### Tools

| Tool | Purpose |
|---|---|
| `tools/merge_config.sh` | Merge an old `dashcam-usb_setup_variables.conf` into a newer sample. |
| `tools/resize-image.sh` | Grow a drive image file. |
| `tools/updatemutableinodes.sh` | Reformat `/mutable` with more inodes if the symlink tree runs out. |
| `tools/checksnapshotlinks.sh` | Check that RecentClips links match the snapshot contents. |
| `tools/createtestfiles.sh` | Fill a drive with dummy Tesla-style recordings for testing. |
| `tools/debian-resizefs.sh` | initramfs hook to shrink the root fs on non-Pi Debian images. |
| `tools/bmw_fake_recorder.py`, `tools/install-ffmpeg-rockchip.sh` | See BMW section above. |

## Configuration

All settings live in one shell file, **`/root/dashcam-usb_setup_variables.conf`**.
Before setup you put it on the boot partition as
`/dashcam-usb/dashcam-usb_setup_variables.conf`, and setup moves it. The annotated
template is
[`dashcam-usb_setup_variables.conf.sample`](../pi-gen-sources/00-dashcam-usb-tweaks/files/dashcam-usb_setup_variables.conf.sample).

The most important variables:

| Group | Variables |
|---|---|
| Source | `REPO` (default `gwmullin`), `REPO_NAME` (default `bmwUSB`), `BRANCH` (default `main-dev`) |
| Network | `SSID`, `WIFIPASS`, `DASHCAM_USB_HOSTNAME`, `AP_SSID`, `AP_PASS` |
| Storage | `CAM_SIZE`, `MUSIC_SIZE`, `LIGHTSHOW_SIZE`, `BOOMBOX_SIZE`, `DATA_DRIVE`, `USE_EXFAT` |
| Archive | `ARCHIVE_SYSTEM`, `ARCHIVE_SERVER`, `SHARE_NAME`, `SHARE_USER`, `SHARE_PASSWORD`, `RSYNC_*`, `RCLONE_*`, `ARCHIVE_DELAY`, `SNAPSHOT_INTERVAL`, `SNAPSHOT_MODE` |
| What to archive | `ARCHIVE_SAVEDCLIPS`, `ARCHIVE_SENTRYCLIPS`, `ARCHIVE_RECENTCLIPS`, `ARCHIVE_TRACKMODECLIPS`, `ARCHIVE_BMWCLIPS` |
| BMW | `BMW_COMPOSE`, `BMW_ARCHIVE_RAW`, `BMW_DELETE_RAW`, `BMW_COMPOSE_*`, `BMW_PROBE*` (see [BMW.md](BMW.md)), `BMW_OBD*` (see [Telemetry.md](Telemetry.md)) |
| Web/remote access | `WEB_USERNAME`, `WEB_PASSWORD` (the web UI is always installed), `SAMBA_ENABLED`, `SSH_ROOT_PUBLIC_KEY`, `SSH_DISABLE_PASSWORD_AUTHENTICATION` |
| Notifications | `<SERVICE>_ENABLED` plus that service's keys, `NOTIFICATION_TITLE` |
| Tuning | `CPU_GOVERNOR`, `DIRTY_BACKGROUND_BYTES`, `DIRTY_RATIO`, `TEMPERATURE_*` |

To change settings on a running device:

```bash
sudo -i
```

```bash
/root/bin/remountfs_rw
```

```bash
nano /root/dashcam-usb_setup_variables.conf
```

```bash
/root/bin/setup-dashcam-usb
```

Re-running `setup-dashcam-usb` is safe. It only redoes what changed. To pull the
latest scripts from `REPO`/`BRANCH`, run `setup-dashcam-usb upgrade` instead.

## Logs and troubleshooting

| What | Where |
|---|---|
| Archive loop activity | `/mutable/archiveloop.log` (web: `/archiveloop.log`) |
| Setup progress/errors | `/dashcam-usb/dashcam-usb-headless-setup.log` |
| Full health report | `sudo /root/bin/setup-dashcam-usb diagnose` (web: Diagnostics) |
| Service status | `systemctl status dashcam-usb`, `journalctl -u dashcam-usb` |
| USB connection state | `cat /sys/class/udc/*/state` (`configured` = the car is using the drive) |
| BMW composite step | `archiveloop.log` lines from `bmwcam`; `bmwcam.py doctor` for encoder checks; held-back clips and failure counts in `/mutable/bmw_state.json` |
| BMW probe | `/tmp/bmw_probe.log`, `/backingfiles/bmwprobe/sessions/` |

Useful manual triggers:

- `touch /tmp/archive_is_reachable` makes the loop act as if the archive
  just appeared.
- `touch /tmp/archive_is_unreachable` (or `force_sync.sh`) makes it act as
  if you left and came back.

## Repository map

```
run/                      runtime scripts, installed to /root/bin
  archiveloop             main daemon
  *_archive/              one directory per archive backend
  bmwcam.py, bmw_probe.py BMW Drive Recorder tooling
setup/pi/                 installer and configure-* steps
setup/generic/            pre-install for non-Raspberry-Pi boards
pi-gen-sources/           custom Raspberry Pi OS image build
www/                      nginx config, web UI, CGI scripts, cttseraser
tools/                    maintenance and development utilities
tests/                    unit/integration tests
doc/                      documentation (you are here)
sample-footage/           local-only real footage (git-ignored)
```

## Development and testing

- **Shell lint:** `./check.sh` runs ShellCheck on the main scripts. CI
  (`.github/workflows/shellcheck.yml`) runs it on every push and PR.
- **BMW tooling:** `python3 tests/test_bmwcam.py` and `python3 tests/test_bmwlive.py`
  (tests that need ffmpeg are skipped without it).
- **Storage setup:** `tests/create-backingfiles-test.sh`,
  `tests/create-backingfiles-partition-test.sh` and `tests/losetuptest.sh`
  exercise partitioning and image creation on loop devices. Run them as root
  on a scratch machine, never on the device.
- **Without the car:** `tools/bmw_fake_recorder.py` plus
  `bmw_probe.py run --dir` (see [BMW.md](BMW.md#testing-without-the-car)), and
  `bmwcam.py compose -n` to print ffmpeg commands without running them.
- **Installing a branch:** set `BRANCH=<your branch>` (and `REPO`/`REPO_NAME`
  for a fork) in the config so `rc.local` and `setup-dashcam-usb` download
  it. On the Radxa, see [RadxaZero3W.md](RadxaZero3W.md).
- More on iterating on the board, conventions and CI coverage:
  [Development.md](Development.md).
