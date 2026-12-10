# Renamed from teslausb

This project started as a fork of [teslausb](https://github.com/marcone/teslausb),
and its scripts, files and services were named after it. They are now named
**Dashcam USB** (`dashcam-usb`). The GitHub repository is still
`gwmullin/bmwUSB`.

Tesla support itself is unchanged: it's an optional integration, used when
its settings (`TESLA_BLE_VIN`, `TESLAFI_API_TOKEN`, `TESSIE_*`, the Tesla
drives and folders) are configured. Names that describe the Tesla car rather
than this project keep "Tesla" in them, like the `TeslaCam` folder the car
writes to and `/mutable/TeslaCam`, which mirrors it.

## Upgrading a board

Run the upgrade as before. The old command name still works:

```bash
sudo -i
/root/bin/setup-teslausb upgrade
```

The board's old setup script downloads the new version and hands over to it,
which moves the board to the new names and reboots. After that the command is
`/root/bin/setup-dashcam-usb` (`setup-teslausb` stays as a link to it).

What the upgrade keeps the same:

- **Hostname.** A board that's already set up keeps its current hostname
  (often `teslausb`, so `teslausb.local` keeps working). To rename it, set
  `export DASHCAM_USB_HOSTNAME=dashcam-usb` (or any name) in the config and
  run setup again. New installs are called `dashcam-usb`.
- **The car's view of the drive.** The USB serial number the car sees stays
  `TeslaUSB-<id>` on boards set up before the rename, so the car keeps
  treating the board as the same drive. The manufacturer and product strings
  change to DashcamUSB. New installs use a `DashcamUSB-<id>` serial.
- **Settings.** `TESLAUSB_HOSTNAME` is still read (as `DASHCAM_USB_HOSTNAME`).
  No other setting changed name.
- **Web UI bookmarks.** Recordings moved from `/TeslaCam/` to `/recordings/`;
  old links redirect.

## What was renamed

| Before | After | Compatibility |
|---|---|---|
| `/root/teslausb_setup_variables.conf` | `/root/dashcam-usb_setup_variables.conf` | The old name is left as a link to the new file |
| `teslausb_setup_variables.conf` on the boot partition (first boot) | `dashcam-usb_setup_variables.conf` | The old name is still accepted |
| `/root/bin/setup-teslausb` | `/root/bin/setup-dashcam-usb` | Link at the old name; `setup/pi/setup-teslausb` in the repo is a stub that runs the new script |
| `/teslausb` (boot partition link) | `/dashcam-usb` | `/teslausb` is kept |
| `TESLAUSB_SETUP_FINISHED` (and `_STARTED`, `_FAILED`) | `DASHCAM_USB_SETUP_*` | Either counts; an existing `TESLAUSB_SETUP_FINISHED` is left in place |
| `teslausb-headless-setup.log` | `dashcam-usb-headless-setup.log` | Moved |
| `TESLAUSB_HOSTNAME` | `DASHCAM_USB_HOSTNAME` | Old name still read |
| `teslausb.service` | `dashcam-usb.service` | Old unit disabled and removed |
| USB gadget `teslausb` | `dashcam-usb` | `disable_gadget.sh` releases either |
| fstab type and `/sbin/mount.teslausb` | `dashcam-usb`, `/sbin/mount.dashcam-usb` | fstab rewritten, old helper removed |
| `auto.teslausb`, `teslausb.autofs` | `auto.dashcam-usb`, `dashcam-usb.autofs` | Old files removed |
| nginx site `teslausb.nginx` | `dashcam-usb.nginx` | Old file removed |
| Access point connection `TESLAUSB_AP`, `/etc/network/if-up.d/teslausb-ap` | `DASHCAM_USB_AP`, `dashcam-usb-ap` | Old ones removed |
| Web path `/TeslaCam/` | `/recordings/` | Redirect |
| `/root/.teslaCamArchiveCredentials` (CIFS) | `/root/.dashcam-usb-archive-credentials` | Old file and fstab line removed |
| `.teslausbtmp` (rsync temp dir on the share) | `.dashcam-usb-tmp` | Old one removed |
| Repo: `teslausb-www/`, `pi-gen-sources/00-teslausb-tweaks/` | `www/`, `pi-gen-sources/00-dashcam-usb-tweaks/` | |
| Default source `marcone/teslausb` | `gwmullin/bmwUSB` | `REPO`/`REPO_NAME` still override it |

## Going back to an older version

The old names that older scripts look for are still there (the config file
link, `/teslausb`, `TESLAUSB_SETUP_FINISHED`, `setup-teslausb`), so pointing
`BRANCH` at an older commit and running `/root/bin/setup-teslausb upgrade`
installs it as before.

## For developers

The compatibility code is marked with comments mentioning the old name
("before the rename"). `migrate_from_teslausb` in
[setup-dashcam-usb](../setup/pi/setup-dashcam-usb) does the one-time moves;
everything else is renamed where setup writes it.
`setup/pi/setup-teslausb` must stay: older boards fetch it on upgrade, and
older images fetch it on first boot.
