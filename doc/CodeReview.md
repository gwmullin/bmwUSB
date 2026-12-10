# Code review: bmwUSB, now Dashcam USB (December 2026)

A review of the repository at commit `3c39e34`. The focus is the BMW
additions from that commit (`bmwcam.py`, `bmw_probe.py`, and the changes to
`archiveloop`, `make_snapshot.sh`, setup and the config sample), plus the
upstream teslausb code they depend on. Issues that came from upstream are
marked **upstream**.

Severity:

* **High**: loses footage or exposes the device.
* **Medium**: wrong output, wasted work, or a broken install path.
* **Low**: cleanup, hardening, or polish.

**Status (after rebasing onto the live-composing work, `633e5b4`):**
issues 1 and 5–11 have been fixed (marked *Fixed* below). Issue 12 was fixed
upstream by the BMW web viewer. Issue 2 changed shape: composites are now kept
on the board and `manage_free_space.sh` can delete them, but only after old
snapshots, so it's still open (see its update). The rest are still open.

At review time the unit tests (`python3 tests/test_bmwcam.py`) passed: 13 tests, including
the ffmpeg-backed ones. The board wasn't reachable during the review, so
none of this was checked on the device.

## Summary

| # | Severity | Area | Issue |
|---|---|---|---|
| 1 | High (*Fixed*) | archiveloop / bmwcam | Clips still being recorded can be uploaded truncated and then marked archived for good |
| 2 | High | archiveloop / space | Composites and probe data on `/backingfiles` make `freespacemanager` delete snapshots mid-archive |
| 3 | High | web UI (**upstream**) | Unauthenticated path traversal, and www-data has passwordless sudo |
| 4 | Medium | install | The generic installer fetches upstream `rc.local`, which can't download this fork |
| 5 | Medium (*Fixed*) | bmwcam | Audio is out of sync when the camera with audio started later |
| 6 | Medium (*Fixed*) | bmwcam | Clip sets are grouped only from the current run's upload list, so partial composites can replace full ones |
| 7 | Medium (*Fixed*) | bmwcam | No timeout on ffmpeg; a hung encoder blocks archiving forever |
| 8 | Medium (*Fixed*) | bmwcam | Sets that always fail are retried on every run and use up the time budget |
| 9 | Medium (*Fixed*) | archiveloop | Uploads wait for all composing to finish, with no time limit by default |
| 10 | Low (*Fixed*) | git | Executable bit dropped from four scripts |
| 11 | Low (*Fixed*) | bmwcam | Bad config values or malformed MP4s crash `compose-list` rather than skipping one set |
| 12 | Low (*Fixed upstream*) | web UI | BMW clips don't show up in the built-in viewer |
| 13 | Low | tools | `install-ffmpeg-rockchip.sh` fails on the read-only root filesystem |
| 14 | Low | archiveloop | The probe starts before the boot-time fsck and cleanup |
| 15 | Low | make_snapshot | An event type taken from a file name can escape `BMWClips/` |
| 16 | Low | misc | Smaller items (listed at the end) |

---

## 1. Clips still being recorded can be uploaded truncated, then never again (High) *Fixed*

**Where:** [run/archiveloop](../run/archiveloop) `archive_teslacam_clips`,
[run/bmwcam.py](../run/bmwcam.py) `cmd_compose_list`.

The archive snapshot is taken `ARCHIVE_DELAY` (20 s) after the Wi-Fi comes
into range, without waiting for the car to stop writing. If the car is still
recording (a Manual recording started just before arriving, or a theft or
parking event while at home), the snapshot holds a half-written MP4.

* `bmwcam.py` sees the file as unreadable and skips the set (good).
* With `BMW_ARCHIVE_RAW=true` (the default), the raw clip is still in the
  upload list. It is uploaded truncated, its link disappears, and its path
  is added to `sentry_files_archived`.
* When a later snapshot holds the finished file, the path matches the
  "already archived" entry, so the finished file is **never uploaded**. The
  truncated copy on the server, with no `moov` box, usually won't play at
  all.

Tesla clips have the same weakness in principle, but `SavedClips`,
`SentryClips` and track mode files are finished when they appear. BMW
recordings of any type are archived the moment they show up.

**Fix:** before upload, drop BMW clips that `inspect_mp4()` doesn't report
as `complete` (no `moov`, open or truncated `mdat`, or a zero-filled tail)
from `sentry_files`, so they're picked up on a later run. `compose-list`
could write that exclusion list itself, since it already inspects the files.

*Fixed:* `compose-list --defer` writes that list and archiveloop prunes it.
Probe data later showed the car writes fragmented MP4, so a file also has
to have its closing `mfra` box to count as finished. A file still unfinished
at the same size after `BMW_INCOMPLETE_RUNS` runs, or one `bmwlive.py` has
already composed after the car stopped writing it, is archived as it is.

## 2. Composites and probe data compete with snapshots for space (High)

**Where:** [run/archiveloop](../run/archiveloop) `freespacemanager`,
[run/manage_free_space.sh](../run/manage_free_space.sh).

`freespacemanager` checks `/backingfiles` every 30 s and deletes the oldest
snapshot whenever free space is below 10 GB + 3 %. The BMW work now writes
to the same filesystem:

* `/backingfiles/bmw_composed/`: about 1 MB per second of video at the
  default 8 Mbit/s, so a 30-minute compose run is about 1.8 GB. Composites
  stay there until an upload succeeds, so they pile up if uploads keep
  failing.
* `/backingfiles/bmwprobe/`: up to `BMW_PROBE_SAVE_PARTIALS_MB` per session,
  plus logs. Sessions are never deleted, and a new one starts on every boot
  while `BMW_PROBE=true`.

On a full drive, composing in the middle of an archive run can push free
space under the reserve. `freespacemanager` then releases the oldest
snapshot, which is usually the one holding the clips being composed or
uploaded. Their links vanish mid-run, and footage that hadn't been archived
yet is gone.

**Fix (choose one or more):** count `bmw_composed` and `bmwprobe` in the
reserve (or keep them off `/backingfiles`); skip composing when free space
is close to the reserve; cap `bmw_composed` and delete the oldest composite
whose sources are already archived; give probe sessions a size limit or
rotation. At minimum, `freespacemanager` should never release a snapshot
while `archive_teslacam_clips` is running. A lock file would do it.

*Update after `9200fd9`/`633e5b4`:* composites now stay on the board after
upload, and `bmwlive.py` spools each recording under
`/backingfiles/bmw_live/` while the car drives. `manage_free_space.sh` now
deletes composites too, but only once snapshots are down to the newest one.
So kept composites (including ones already uploaded) still make it release
old snapshots first, and those can hold raw clips that haven't been archived
yet, for example after a few days away from home. The mid-archive race is
unchanged. Suggested change: delete *uploaded* composites before any
snapshot that still has unarchived files, and keep the archive-time lock.

## 3. Web UI: unauthenticated file access as root (High, **upstream**)

**Where:** [www/html/cgi-bin/](../www/html/cgi-bin/),
[setup/pi/configure-web.sh](../setup/pi/configure-web.sh).

* Basic auth is **off** unless `WEB_USERNAME`/`WEB_PASSWORD` are set.
* `ls.sh`, `rm.sh`, `mv.sh`, `cp.sh`, `mkdir.sh`, `upload.sh`,
  `download.sh` and `downloadzip.sh` all `cd "$DOCUMENT_ROOT/${urlargs[0]}"`
  with a URL-decoded value and no check, so `../../..` reaches any path the
  CGI user can access. Later arguments go straight to `rm -r`, `mv` and `cp`,
  so they can also be options such as `--target-directory=...`.
* `configure-web.sh` gives `www-data` `NOPASSWD: ALL` sudo.

So anyone on the same network (home Wi-Fi, or the teslausb AP if its
password leaks) can read and delete anything www-data can, and the sudo rule
makes www-data root-equivalent for any future CGI bug.

**Fix:** turn on basic auth for this fork's setup (or require a password
in the config); in each CGI, resolve the path with `realpath -m` and refuse
anything outside an allowlist (`/var/www/html/TeslaCam`, `/var/www/html/fs`);
pass `--` before file arguments; limit the sudoers entry to the specific
commands the CGI scripts run (`vcgencmd`, `setup-dashcam-usb diagnose`,
`enable_gadget.sh`/`disable_gadget.sh`, `reboot`, `tesla-control`, `grep` on
the config).

## 4. The generic installer can't install this fork (Medium)

**Where:** [setup/generic/install.sh](../setup/generic/install.sh) lines 91,
115, 148, 157 and 170.

The Radxa uses the generic installer. It hardcodes
`raw.githubusercontent.com/marcone/teslausb/main-dev/...` for `rc.local`,
the config sample, the resize helper and its own re-run after shrinking the
root filesystem. Upstream `rc.local` builds URLs as
`$REPO/teslausb/$BRANCH`, with no `REPO_NAME`, so with `REPO=gwmullin` it
asks for `github.com/gwmullin/teslausb/...` and retries forever. The new
`REPO_NAME` setting only helps after the fork's own `rc.local` is on the
board. The workaround is in [RadxaZero3W.md](RadxaZero3W.md).

**Fix:** add `REPO`/`REPO_NAME`/`BRANCH` variables at the top of
`install.sh` (defaulting to this fork) and use them in all five URLs.
Also point the "instructions are at ..." message and the config sample at
this fork.

**Status:** fixed in the rename to Dashcam USB ([Rename.md](Rename.md)):
`install.sh` downloads from this repository, and setup defaults to it.

## 5. Composite audio is out of sync (Medium) *Fixed*

**Where:** [run/bmwcam.py](../run/bmwcam.py) `build_command`, around line
529.

Video from a camera that started `off` seconds after the earliest one is
delayed with `tpad=start_duration=off`. Audio is mapped straight from that
camera's input (`-map N:a:0`) with no delay. If the audio camera isn't the
earliest, audio plays up to `BMW_GROUP_TOLERANCE` (2 s) **ahead** of its
picture.

**Fix:** route audio through the filter graph:
`[N:a]asetpts=PTS-STARTPTS,adelay=delays=<off_ms>:all=1[aout]`, then
`-map [aout]`. Also add a test with an offset audio camera.

## 6. Sets are grouped only from the current upload list (Medium) *Fixed*

**Where:** [run/bmwcam.py](../run/bmwcam.py) `cmd_compose_list`.

`compose-list` groups only the clips in this run's candidate list. Any
camera already archived, or filtered out (under 100 kB, or removed by
`archive-filter`), is missing from the set. When a run is interrupted after
some raw clips were uploaded:

* With `rclone_archive`, which doesn't stop on errors, the composite can be
  uploaded and deleted locally while some raw clips failed. On the next run
  the leftover cameras form a 1-2 camera set with the **same output path**
  (when the stamps match), which then **overwrites the full composite** on
  the server.
* When the leftover camera's stamp differs by a second, a second, partial
  composite is uploaded next to the full one.

**Fix:** for every candidate clip, also load the other cameras in the same
`BMWClips/<type>/<date>/` folder under `--root`, group them all, and compose
each set that contains at least one candidate. Ignore siblings under 100 kB
or not `complete`, so one bad file doesn't sink the set. Keep the map
limited to candidate clips.

## 7. No timeout on ffmpeg (Medium) *Fixed*

**Where:** [run/bmwcam.py](../run/bmwcam.py) `compose_set`, line 568.

`subprocess.run(cmd, ...)` has no timeout. MPP/RGA hangs are not unusual on
vendor kernels; if ffmpeg hangs, `compose-list` never returns, archiveloop
never uploads, and the drive is never handed back to the car until a reboot.
`BMW_COMPOSE_MAX_SECONDS` only applies between sets.

**Fix:** pass `timeout=` (for example `max(300, 10 * total_duration)`, or a
`BMW_COMPOSE_TIMEOUT` setting), kill ffmpeg on `TimeoutExpired`, delete the
`.partial` file and raise `RuntimeError`.

## 8. Sets that always fail are retried every run (Medium) *Fixed*

**Where:** [run/bmwcam.py](../run/bmwcam.py) `cmd_compose_list`.

A set whose input is permanently unreadable (a truncated file from a power
cut, say) raises on every archive run and is never added to the map. With
`BMW_ARCHIVE_RAW=false` its raw clips are uploaded as a fallback, which is
fine. With `BMW_ARCHIVE_RAW=true` the raw clips are archived and leave the
list, which is also fine. But while it stays in the list (the issue 1
scenario), each run spends ffprobe time on it, and once the encoder runs
(failures partway through) it uses up the time budget again and again.

**Fix:** record failures (set stamp and type, failure count) in a small
state file under `/backingfiles/bmw_composed/`, and stop trying after N
attempts, logging once.

## 9. Uploads wait for all composing to finish (Medium) *Fixed*

*Fixed by making 1800 s the default time budget. Raw clips still upload after composing.*

**Where:** [run/archiveloop](../run/archiveloop), the compose step before
`archive-clips.sh`.

Composing runs before any upload starts, and `BMW_COMPOSE_MAX_SECONDS`
defaults to `0` (no limit). The config sample suggests 1800 but leaves it
commented out. After a long drive with all four cameras, the car may be
driven away again before a single file is uploaded, and the CPU runs hot in
the meantime.

**Fix:** default `BMW_COMPOSE_MAX_SECONDS` to something like 1800, or
upload the raw clips first and compose afterwards (uploading composites in
the same run or the next one).

## 10. Executable bit dropped from four scripts (Low) *Fixed*

Commit `3c39e34` changed `run/archiveloop`, `run/make_snapshot.sh`,
`setup/pi/setup-dashcam-usb` and `pi-gen-sources/.../rc.local` from mode 755 to
644, and the working-tree copies are `-rw-------`. Installed copies are
fine, because `copy_script` runs `chmod +x`. But anything that runs them
straight from a checkout or a tarball fails (`./check.sh` still works
because it calls shellcheck, not the scripts). The image build and the
generic installer, which does `chmod a+x /etc/rc.local` itself, aren't
affected.

**Fix:**

```bash
git update-index --chmod=+x run/archiveloop run/make_snapshot.sh setup/pi/setup-dashcam-usb pi-gen-sources/00-dashcam-usb-tweaks/files/rc.local
```

## 11. One bad value or file crashes `compose-list` (Low) *Fixed*

**Where:** [run/bmwcam.py](../run/bmwcam.py).

`compose-list` catches only `RuntimeError` and `OSError` for each set:

* a typo in `BMW_COMPOSE_TILE` (`960`), `BMW_COMPOSE_LAYOUT`,
  `BMW_COMPOSE_FPS` or `BMW_GROUP_TOLERANCE` raises `ValueError`;
* a malformed `moov` from the car can raise `struct.error` or `IndexError`
  in `_parse_trak()` / `inspect_mp4()`. This is reachable through
  `ffprobe()`'s fallback, which catches only `OSError`.

Either way the script exits with a traceback before writing `--out-list`,
so composites from earlier runs aren't uploaded either. archiveloop goes on
and only logs "BMW compose step failed".

**Fix:** check the env settings once at startup with a clear message;
catch `Exception` per set (logging it), and make `inspect_mp4` treat
parse errors as `truncated`. `bmw_probe.mp4_summary` already does this.

## 12. BMW clips don't show up in the web viewer (Low) *Fixed upstream*

*Fixed upstream in `62cb58f`, `9200fd9` and `ad5708d`: the viewer has a BMW
menu fed by `bmwcam.py weblist`.*

**Where:** [www/html/index.html](../www/html/index.html)
around line 2852.

`videolist.sh` lists every link under `/mutable/TeslaCam`, including
`BMWClips/<type>/<date>/<file>`. The viewer splits each path into exactly
`group/sequence/file` and only recognises Tesla camera names in lower case
(`front`, `back`, `left_repeater`, ...). BMW paths have four parts and
names like `Camera_Front`, so they're ignored. The file browser still shows
them.

**Fix:** add a BMW group to the viewer (sequence = `<type>/<date>`, map
`Camera_Front|Rear|Left|Right` onto the front/back/left/right tiles), or
have `videolist.sh` list BMW clips in a form the viewer already
understands.

## 13. `install-ffmpeg-rockchip.sh` on a read-only root (Low)

**Where:** [tools/install-ffmpeg-rockchip.sh](../tools/install-ffmpeg-rockchip.sh).

After setup the root filesystem is read-only, so `apt-get`, the
`/root/ffmpeg-rockchip-build` checkout and `make install` into `/usr/local`
all fail unless `remountfs_rw` was run first. The script doesn't say so,
and isn't installed onto the board.

**Fix:** call `/root/bin/remountfs_rw` when it exists (and say a reboot
is needed afterwards); consider building in `/backingfiles` or `/tmp` and
deleting the build tree afterwards, since it's several hundred MB on the SD
card.

## 14. The probe starts before boot-time repairs (Low)

**Where:** [run/archiveloop](../run/archiveloop), the `BMW_PROBE` block.

The probe starts before `fix_errors_in_images` and `clean_cam_mount boot`,
which run fsck on and mount `cam_disk.bin` read-write. Reflinks taken while
fsck is writing can be inconsistent, and the first polls record the Pi's own
cleanup as if the car had done it (deletions of `FSCK*.REC` files and short
clips).

**Fix:** start the probe after `connect_usb_drives_to_host`.

## 15. An event type from a file name can escape `BMWClips/` (Low)

**Where:** [run/make_snapshot.sh](../run/make_snapshot.sh) line 111.

The `<type>` part of the name goes straight into
`mkdir -p "$bmw/<type>/<date>"`. A file named
`2026-01-01_00-00-00_.._Camera_Front.mp4` creates links in
`/mutable/TeslaCam/2026-01-01/`. The input comes from the car (or whoever
can write to the USB drive), so the risk is low, but it's cheap to reject
types that are `.`/`..` or contain characters outside `[A-Za-z0-9_-]`.

## 16. Smaller items (Low)

* **Short-clip filter is case-sensitive.** archiveloop's under-100 kB
  filter and `clean_cam_mount` use `-name '*.mp4'`, but BMW matching
  elsewhere ignores case, so `.MP4` clips skip the filter. Use `-iname`.
* ~~**Completion message doesn't count composites.**~~ Fixed upstream in
  `9200fd9`.
* **`apt-get install ffmpeg` pulls in a lot.** In `install_bmw_dependencies`,
  add `--no-install-recommends` to keep X and desktop libraries off the SD
  card.
* **Redundant exception list.** `bmw_probe.mp4_summary` catches
  `(OSError, ValueError, IndexError, Exception)`, which is just `Exception`.
* **Open file handles.** `cmd_doctor` and `udc_state` read sysfs with
  `open(...).read()` and never close; the tests leak file handles too
  (`ResourceWarning`).
* **CI coverage.** `check.sh` doesn't shellcheck `run/make_snapshot.sh`,
  `run/release_snapshot.sh`, `run/manage_free_space.sh` or the archive
  modules, and CI doesn't run `tests/test_bmwcam.py`. Adding
  `python3 tests/test_bmwcam.py` to the workflow costs nothing (the ffmpeg
  tests skip themselves).
* **Upstream URLs in user-facing messages.** The setup banner in
  `install.sh`, `doc/OneStepSetup.md` and the config sample still send users
  to `marcone/teslausb` for this fork's instructions. (Fixed in the rename.)
* **Local secrets.** `.ssh-claude/` (an SSH private key) is git-ignored in
  the uncommitted `.gitignore` change. Commit that change so the key can't
  be added by accident.

## Things that look right

* Snapshot-only access to the car's drive is respected everywhere, including
  the probe (reflink, read-only mount, no fsck).
* `archive-clips.sh` already takes any number of `ROOT LIST` pairs in every
  module, so the extra composite pair needs no module changes.
* `compose_set` writes to `.partial` and renames, and `compose-list` checks
  `complete` before reusing an output, so interrupted runs don't upload
  broken composites.
* With `BMW_ARCHIVE_RAW=false`, a raw clip is only marked archived after its
  composite is recorded in `.uploaded`. `compose-list --composites-only`
  holds back the raw clips of sets that aren't composed yet (time budget,
  live composing, a failure that will be retried), and falls back to
  uploading raw only when composing is unavailable or given up.
* `bmw_probe` tolerates truncated JSONL after power loss and survives
  parse errors.
