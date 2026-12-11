# Changing settings from the web UI

The **Settings** tab shows every option from
`dashcam-usb_setup_variables.conf` (see the
[sample file](../pi-gen-sources/00-dashcam-usb-tweaks/files/dashcam-usb_setup_variables.conf.sample)),
grouped by category: Network, Archiving, BMW recordings, Vehicle telemetry,
Drives & snapshots, Notifications, Keep car awake (Tesla), Access & security
and System. Variables that have no control of their own are listed under
**Other variables**, where you can also add new ones. Use the search box to
find a setting in any category. Rarely used settings are hidden until you
tick **Show advanced settings**.

## How changes are saved

Settings are kept in `/root/dashcam-usb_setup_variables.conf`, on the root
filesystem, which is read-only once setup is done. When you click Save,
`run/dashcam_settings.py` (run by `cgi-bin/settings.sh` through sudo):

1. checks every value (numbers, sizes, addresses, ...) and changes nothing if
   any value is wrong; it also refuses while setup is running,
2. remounts `/` read-write, but only if it's read-only,
3. writes the new file next to the old one, checks that bash can still source
   it, then puts it in place of the old one,
4. keeps the previous version in `/mutable/settings-backups/` (the last 20),
5. remounts `/` read-only again.

The file keeps its comments and layout. A setting that is already there is
changed on its own line (a value spread over several lines is replaced as a
whole). A new one goes just below its commented-out sample line, or at the
end under `# Set from the web UI`. Clearing a setting comments its line out.
Setting an option also comments out its old name (for example `camsize` for
`CAM_SIZE`).

Passwords, keys and tokens are never sent to the browser: the page only
shows whether they are set. That includes variables under Other variables
whose names contain PASS, SECRET, TOKEN, PSK, KEY or CREDENTIAL. Names the
system uses (`PATH`, `LD_*`, `BASH_*`, ...) can't be added.

The page saves with a JSON request; `settings.sh` refuses anything else, so
another website open in the same browser can't change settings through it.

The same works from a shell:

```
sudo /root/bin/dashcam_settings.py set BMW_LIVE=true ARCHIVE_DELAY=30
sudo /root/bin/dashcam_settings.py set ARCHIVE_DELAY=    # clear it
sudo /root/bin/dashcam_settings.py get BMW_LIVE
```

## When changes take effect

Each setting has a badge saying how it is applied:

| Badge | Meaning |
|---|---|
| Applied right away | Done when you save (Wi-Fi networks, kept where the board's network software expects them: see [Networking.md](Networking.md)). |
| Service restart | Read by archiveloop when it starts. After saving, click **Restart service now**. |
| Needs setup | Applied by setup (access point, sharing, archive server details, drive sizes, ...). Click **Re-run setup**. |
| When created | Only used when something is first created (exFAT for new drives, growing the root partition). |

**Restart service now** stops the service, takes the drives from the car,
and starts the service again. That's what happens at boot: archiveloop checks
the drive images (fsck) when it starts, which mustn't happen while the car is
writing to them. The car gets the drives back once they've been checked,
usually within a minute, and an archive run in progress starts over.

**Re-run setup** runs `setup-dashcam-usb upgrade`, the same as from a shell:
it stops archiving, makes `/` writable, fetches the latest scripts, runs
setup and reboots the board. Follow it in Logs › Setup Log.

## Software update

**System › Software Update** shows the version setup installed (the commit
it downloaded, recorded in `/root/dashcam-usb.version`) and where updates
come from (`REPO`, `REPO_NAME` and `BRANCH`, as setup works them out).
**Check for Updates** asks GitHub, from the board, which commits the branch
has that the board doesn't. **Update Now** runs `setup-dashcam-usb upgrade`,
exactly as Re-run setup does: archiving stops, the board downloads the
latest scripts, re-runs setup and reboots. Boards set up before the version
file existed show "Unknown" until their first update.

Some settings ask before saving, because setup acts on them destructively:

- **Drive sizes**: when setup runs, a drive whose size has changed is created
  again, empty, and a drive whose size is cleared is deleted. Sizes are whole
  numbers with an optional K, M or G (what setup understands).
- **Separate data drive**: setup wipes and repartitions it unless it already
  holds the board's data partitions.
- **Snapshots enabled**: turning it off makes setup use a `no-snapshots`
  branch, which this repository doesn't have, so setup would fail.
- **Delete raw clips**: the composites become the only copy.

## Wi-Fi

**Scan…** next to the network name lists nearby networks. Saving a network
name and password also adds the network to the board's saved networks
(NetworkManager, or wpa_supplicant without it), so the board joins it
whenever it is in range, without re-running setup. Under **Saved networks**
you can add more networks, including hidden ones, and forget networks. The
board's own access point is listed but can only be changed under Access
point. Without NetworkManager, scanning uses `iw` and networks are written to
`/etc/wpa_supplicant/wpa_supplicant.conf` (with the derived key, not the
password).

## Bluetooth

Under Vehicle telemetry, **Scan for devices** lists nearby Bluetooth devices
and marks the ones that look like OBD-II dongles. From the list you can pair
a device, remove a pairing, or make a device the default dongle
(`BMW_OBD_DEVICE`). Pairings are kept in `/var/lib/bluetooth`, which setup
moves to `/mutable`. Scanning needs bluez and `bmwobd.py`, which setup
installs when archiving and telemetry are configured.

## Tests

```
python3 tests/test_dashcam_settings.py
python3 tests/test_netcaps.py
node --test tests/test_webui_settings.mjs
node --test tests/test_webui_update.mjs
```

The Python tests cover reading and editing the file (checked against bash
itself), validation, saving and backups, remounting, the restart and setup
actions, Wi-Fi with NetworkManager, netplan, wpa_supplicant and iwd, Bluetooth, and
`settings.sh`. They use temporary files and fake `nmcli`, `bluetoothctl`,
`systemctl` and `mount`, so they run anywhere.
