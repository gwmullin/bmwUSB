# BMW Drive Recorder support

Dashcam USB supports the BMW Drive Recorder, running on a Radxa Zero 3W
(RK3566). The car writes to the emulated USB drive as before; this document
covers what's different for BMW footage.
For how the system as a whole works (snapshots, the archive loop, every
component), see [Architecture.md](Architecture.md).

## File naming

The car writes one file per camera per recording:

```
2026-10-07_08-27-18_Manual_Camera_Left.mp4
<date>     <time>   <type> _Camera_<position>.mp4
```

* Positions: `Front`, `Rear`, `Left`, `Right`. Each one is optional (the driver
  picks which cameras record), so a recording can have 1–4 files.
* Type: `Manual` for a recording the driver started. The car also records on
  theft attempts and accidents; the exact type strings for those aren't
  confirmed yet, so any type is accepted and passed through. Run the probe
  (below) or `bmwcam.py scan` on real footage to see them.
* Matching is case-insensitive. Files can be anywhere on the drive; the car
  puts each recording in `DriveRecorder/<date>_<time>_<type>_USB/`.
* Format (from the probe, Dec 2026): fragmented MP4, H.264 1024x576 at
  about 30 fps, video only (no audio), roughly 5 Mbit/s per camera. Each file
  is `ftyp`, `moov` (no samples), then one `moof`+`mdat` fragment per second
  or so, and an `mfra` box once the recording is finished. The car updates
  the directory entry's size about every 30 s while recording.

Files of the same type whose timestamps are within 2 seconds of each other
(`BMW_GROUP_TOLERANCE`) form one *clip set*.

## Live composing

While the car records, `bmwlive.py` builds each recording's composite as the
fragments land, so it's normally ready within about a minute of the
recording ending, before the car gets home. See
[LiveTranscoding.md](LiveTranscoding.md). Recordings it didn't handle (for
example ones already finished before the board started) are composed at
archive time as described below.

## What happens on archive

1. `make_snapshot.sh` links every BMW clip in the snapshot into
   `/mutable/TeslaCam/BMWClips/<type>/<date>/`, next to the Tesla folders.
2. `archiveloop` picks up `BMWClips/*` like SavedClips (`ARCHIVE_BMWCLIPS`).
3. `bmwcam.py compose-list` holds back any clip that isn't a finished MP4
   yet, together with the rest of its clip set, so nothing is uploaded
   truncated. For the car's fragmented files "finished" means the `mfra` box
   is present, since a snapshot taken between two fragments otherwise looks
   complete. A clip still unfinished at the same size after
   `BMW_INCOMPLETE_RUNS` archive runs was cut off (for example by a power
   loss) and is uploaded as it is (with `BMW_ARCHIVE_RAW=false` it is
   composed with the rest of its set instead, if ffprobe can still read it).
4. It then re-encodes each clip set that doesn't have a composite yet (most
   will already have been composed live) into a single H.265 video in
   `/backingfiles/bmw_composed/`, uploaded to
   `BMWComposed/<type>/<date>/<stamp>_<type>_Composite.mp4`. A set always
   includes every finished camera file in its folder, even ones archived on
   an earlier run, so a partly archived recording still gets a full
   composite. A set that fails `BMW_COMPOSE_MAX_FAILURES` times is given up
   on; counters are kept in `/mutable/bmw_state.json`. This also runs with
   `ARCHIVE_SYSTEM=none`, in which case composites are only kept on the
   board.
5. **Composites stay on the board after upload.** archiveloop uploads a hard
   link from `/backingfiles/bmw_upload/` (every archive module deletes what it
   uploads), so the composite itself is kept. Uploaded composites are listed
   in `/backingfiles/bmw_composed/.uploaded` and aren't uploaded again.
6. Raw clips are uploaded too unless `BMW_ARCHIVE_RAW=false`. With that
   setting a raw clip that went into a composite isn't uploaded: it is
   marked archived once its composite has been uploaded, and is then deleted
   from the car's drive when space is needed. A set that isn't composed yet
   keeps its raw clips on the car's drive for the next run: when the
   `BMW_COMPOSE_MAX_SECONDS` budget ran out, while `bmwlive.py` is still
   composing it, or after a failed attempt that will be retried. Only a set
   that can't be composed at all (no hardware encoder, `BMW_COMPOSE=false`,
   or given up after `BMW_COMPOSE_MAX_FAILURES`) has its raw clips uploaded
   instead, so they aren't lost; the archive log says so when it happens.
7. When space is low after archiving, archived BMW clips on the car's drive
   are deleted oldest first, like Tesla clips.

### Which footage is deleted first

Composites are kept in preference to raw footage. When `/backingfiles` runs
low (`manage_free_space.sh`, the same check that protects room for new
recordings):

1. Old snapshots (raw footage) are deleted, oldest first, down to the newest
   one.
2. Then composites that have been uploaded, oldest first.
3. Then composites that haven't been uploaded yet, oldest first, with a
   warning in `archiveloop.log`. This only happens when there's nothing else
   left to delete, because the car must always have room to record.

On the car's drive itself, raw clips are deleted oldest first after a
successful archive run, as before. Composites aren't on the car's drive, so
they aren't affected.

At the default 8 Mbit/s a composite takes about 60 MB per minute of
recording.

### Composite layout

| Cameras present | Output |
|---|---|
| 4 | 2x2 grid |
| 3 | 2x2 grid, missing camera's tile black |
| 2 | side by side |
| 1 | plain H.265 re-encode |

Default grid (`BMW_COMPOSE_LAYOUT="Front,Rear;Left,Right"`):

```
+-------+-------+
| Front | Rear  |
+-------+-------+
| Left  | Right |
+-------+-------+
```

Each camera is scaled to fit a 960x540 tile (`BMW_COMPOSE_TILE`, or `native`)
with black bars if its aspect ratio differs, so a 4-camera composite is
1920x1080. That matches the RK3566 encoder's rated 1080p60, which leaves
about 2x realtime headroom for 30 fps footage. Larger tiles may exceed what
the encoder can do in realtime. A camera that started later than the others
(by its filename timestamp) is delayed by that amount. Audio comes from the
first camera that has an audio track and is delayed along with its video (the
Drive Recorder's own files have no audio). Output is tagged `hvc1` with
faststart, so it plays in QuickTime/Safari.

### Hardware encoding

`bmwcam.py` picks the fastest path available (`BMW_COMPOSE_ACCEL`, default
`auto`):

* `rkmpp`: MPP hardware decode, RGA hardware scaling, MPP HEVC encode. Needs
  [ffmpeg-rockchip](https://github.com/nyanmisaka/ffmpeg-rockchip).
* `rkmpp-enc`: software decode and scale, MPP HEVC encode.
* `software`: libx265 `ultrafast`. Far slower than realtime on the A55
  cores, so the archive step skips composites in this mode unless
  `BMW_COMPOSE_ALLOW_SOFTWARE=true`.

To build ffmpeg-rockchip on the board (vendor kernel required):

```
sudo tools/install-ffmpeg-rockchip.sh
/root/bin/bmwcam.py doctor          # checks devices/encoders, runs a benchmark
```

`doctor` encodes four synthetic 1080p30 cameras into a composite and reports
the speed as a multiple of realtime.

### Web viewer

The viewer on the board's web page (Viewer tab) has a **BMW** menu next to
the Tesla ones. Recordings are listed by day, one entry per recording, with
the event type shown when it isn't `Manual`. Selecting one plays all of its
cameras together: Front in the front tile, Rear in the rear tile, Left and
Right in the side tiles. The timeline uses the recording's real length.
Cameras are lined up by the start times in their file names (a camera that
started a second late starts a second in), not by their lengths: browsers
can report the length of a fragmented MP4 as unknown. If a camera can't
start, the reason is shown under the clip's time.

If the board has the recording's composite, a **Combined video** link opens
it, marked "(uploaded)" or "(not uploaded yet)". Recordings whose raw clips
have been deleted are still listed as long as their composite is on the
board, and play the composite in the main tile.

The camera chips above the video (**All**, **Front**, **Rear**, ...) show one
camera on its own; tapping a camera does the same, and tapping it again goes
back to all of them. On a composite they zoom to that camera's tile and hide
the others, so it behaves like a camera of its own. `weblist` reports each
composite's tile order (`composite_layout`), read from the note `bmwcam.py`
writes into the file's comment metadata, or worked out from the cameras for
composites without one. If neither is known, the viewer guesses the grid from
the picture's shape and names the tiles by position.

Any video can be zoomed: pinch or double tap on a phone; the scroll wheel,
a trackpad pinch, double click or the zoom buttons on a computer. Drag to
move around a zoomed video. In the grid each camera zooms on its own. Keys:
Space (play/pause), ← → (10 s; with Shift 1 s), `,` `.` (a frame back or on),
`+` `-` (zoom), Esc (zoom back out), `0`-`6` (camera chips), M (sound),
F (full screen).

Composites are H.265. Safari plays them; Chrome and Edge only do when the
computer has an HEVC hardware decoder; Firefox mostly doesn't. Download the
file or use VLC if it doesn't play.

The list comes from `cgi-bin/bmwclips.sh`, which runs `bmwcam.py weblist`.
That reads each clip's length from its MP4 header and caches the result in
`/tmp/bmwcam_durations.json`, since snapshot files never change. The finished
list is kept in `/tmp/bmwcam_durations.json.list` and reused until a clip
link, composite or snapshot is added or removed, so reloading the page is
cheap. Only one run builds the list at a time (lock
`/tmp/bmwcam_durations.json.lock`); others wait for it, up to 2 minutes,
rather than scanning too. Clips in snapshots are checked through the
snapshot's `snap.bin`, not by following the link, so listing doesn't
loop-mount every snapshot.

In the **Recordings** tab, `BMWClips` holds the raw clips and `BMWComposed`
the composites on the board (also at `/BMWComposed/`). `BMWComposed` is a
link in `/mutable/TeslaCam` to `/backingfiles/bmw_composed/BMWComposed`, so it
also appears in the Samba share when that's enabled.

### Manual use

```
bmwcam.py scan /path/to/clips              # list clip sets and event types
bmwcam.py compose /path/to/clips -o out/   # build composites
bmwcam.py compose clips -o out -n          # print the ffmpeg commands only
bmwcam.py inspect file.mp4 -v              # MP4 box structure, works on partial files
bmwcam.py weblist                          # JSON list the web viewer uses
```

## Near-realtime re-encoding: the probe experiment

The goal is to re-encode while the car is still recording, so there's
nothing left to do when the car gets home. Whether that's possible depends on
how the car writes files, which we have to observe. `bmw_probe.py` records
that.

### What it does

Every few seconds the probe takes a copy-on-write reflink of
`/backingfiles/cam_disk.bin` (the way `make_snapshot.sh` does, so the image the car
is writing is never mounted on the Pi) and mounts it read-only. It walks
every file and records changes: new files, size growth, in-place changes,
deletions, renames. For each MP4 it logs the box layout (where `moov` and
`mdat` sit, whether `mdat` is still open, whether the file is fragmented).
Separately, once a second, it logs the USB gadget's write counters and the
USB controller state (when the car connects or drops the drive).

When it stops (Ctrl-C, SIGTERM or `--duration`), it writes a `summary.txt`
that answers the key questions:

* Does the file size grow while recording, or do files show up complete?
* Does the car preallocate (full size from the start, zero-filled tail)?
* Is `moov` written at the end on close (classic), at the start, or is the
  file fragmented?
* Is the header rewritten in place? Are files renamed or deleted?
* Segment lengths, codec/resolution/fps, camera start skew, gadget write
  rate, and free space versus visible file growth (data written before the
  directory entry is updated).

### Running it in the car

Either set it to start at boot (in `dashcam-usb_setup_variables.conf`):

```
export BMW_PROBE=true
export BMW_PROBE_INTERVAL=5
export BMW_PROBE_SAVE_PARTIALS_MB=2000
```

or start it by hand over SSH (for example via the board's Wi-Fi AP):

```
sudo /root/bin/bmw_probe.py run --interval 2 --save-partials 2000
```

`--save-partials` keeps a copy of each MP4 the first time it's seen
unfinished, and again once it's finished, up to the given number of MB. These
pairs are what we need to develop tailing code offline.

Suggested test drive:

1. Start the car and let it recognise the drive.
2. Start a Manual recording with all four cameras enabled and let it finish.
3. Do it again with only two cameras enabled.
4. Start a recording and switch the car off part way through, to see how a
   cut-off recording looks (finalised or truncated?).
5. If the car has a continuous/loop mode, leave it running for a while.
6. Note the clock time of each action. The Pi has no RTC, so its clock may be
   off until it reaches Wi-Fi.

Then, at home:

```
sudo /root/bin/bmw_probe.py list
sudo /root/bin/bmw_probe.py analyze /backingfiles/bmwprobe/sessions/<id>
scp -r root@<pi>:/backingfiles/bmwprobe/sessions/<id> .
```

### Testing without the car

`tools/bmw_fake_recorder.py` writes synthetic BMW-named clips progressively,
using a choice of write strategies (`classic`, `faststart`, `fragmented`,
`prealloc`, `atclose`), and the probe can watch a plain directory:

```
bmw_probe.py --base /tmp/probe run --dir /tmp/cam --interval 1 --duration 60 &
tools/bmw_fake_recorder.py /tmp/cam --mode classic --segment 20 --segments 2
```

### Choosing a tailing strategy from the results

| Probe finding | Tailing approach |
|---|---|
| Fragmented MP4, size grows | Read new `moof`/`mdat` fragments as they land and feed ffmpeg incrementally. Easiest case. |
| Classic MP4 (`moov` at end), size grows | Parse length-prefixed NAL units straight out of the open `mdat`, using SPS/PPS from a previous complete file from the same camera, and feed an Annex-B stream to the encoder. Timestamps come from the frame rate. |
| Preallocated files | As above, but the end of the data has to be found by content (the zero-filled tail) because the size doesn't change. |
| Files appear only when complete | No tailing. Compose each clip set as soon as all its cameras have closed, which is still near-realtime if segments are short. |

All of these have to read the drive through snapshots, never the live image,
which caps latency at roughly the snapshot interval plus segment overhead.

## Configuration reference

All variables go in the config file as `export NAME=value`. On an installed
system the active file is `/root/dashcam-usb_setup_variables.conf` (edit it after
`/root/bin/remountfs_rw`, or put a complete replacement in
`/dashcam-usb/dashcam-usb_setup_variables.conf`, which is moved into place at the
next boot). archiveloop reads it at startup, so changes take effect after a
reboot; setup doesn't need to run again. The `bmwcam.py` variables also work
on the command line, e.g. `BMW_COMPOSE_TILE=native bmwcam.py compose ...`.
The live composer's settings (`BMW_LIVE*`) are in
[LiveTranscoding.md](LiveTranscoding.md), and the OBD-II telemetry settings
(`BMW_OBD*`) in [Telemetry.md](Telemetry.md).

### Archiving

| Variable | Default | Effect |
|---|---|---|
| `ARCHIVE_BMWCLIPS` | `true` | Archive raw BMW clips (`BMWClips/<type>/<date>/`). |
| `BMW_COMPOSE` | `true` | Build composites before uploading. Skipped when `ARCHIVE_SYSTEM=none`. |
| `BMW_ARCHIVE_RAW` | `true` | `false`: upload only composites. A raw clip is marked archived once its composite is uploaded. Raw clips of a set that isn't composed yet wait for a later run; they are uploaded raw only if the set can't be composed (no hardware encoder, `BMW_COMPOSE=false`, or given up after `BMW_COMPOSE_MAX_FAILURES`). |
| `SNAPSHOT_MODE` | `hourly` | `archive`: no hourly snapshots. One is taken just before each archive run and released after it, and leftovers are released at startup. Every snapshot shares blocks with `cam_disk.bin`, so while one exists the car's writes are copy-on-write and fragment the image, which slows bmwlive's 5-second snapshots. bmwlive spools its own copy of each recording, and recordings it misses are composed from the archive-time snapshot. Between runs the viewer shows composites only, and connecting to the Samba share takes a snapshot that lasts until the next run. Not for Tesla cars (RecentClips is only kept by hourly snapshots). |
| `BMW_DELETE_RAW` | `false` | `true`: delete a recording's raw clips from the car's drive once its composite is done. Done whenever the drive is cleaned, since files can't be deleted while the car has it: at every boot (before the car gets the drive) and after an archive run that needs space. So a recording composed live while driving is deleted from the car's drive the next time the board starts. Whatever builds a composite (bmwlive, or the archive step) records in `/backingfiles/bmw_composed/.sources/` each camera's raw file and how many of its bytes went in. A raw file is only deleted when its composite is finished, bmwlive isn't working on it, and the file is no bigger than what went in; otherwise it's kept and the reason is logged. So a camera that was cut short in the composite (an I/O error while the car was recording) keeps its raw file, and composites made before this record existed keep all their raw files. Only file sizes are compared, so the car isn't kept waiting for its drive. Ignored while raw clips are uploaded (an archive system with `BMW_ARCHIVE_RAW=true`). With `ARCHIVE_SYSTEM=none` this is the only thing that frees space on the car's drive, since no archive run ever happens. The composites on the device are then the only copy; `manage_free_space.sh` still deletes the oldest when `/backingfiles` runs low. Try `bmwcam.py prune-raw --root <mounted drive> --dry-run` to see what would go. |
| `BMW_COMPOSE_MAX_SECONDS` | `1800` | Stop starting new composites after this many seconds per archive run (`0` = no limit). Remaining sets wait for the next run. Uploads start only after composing, so this also bounds the delay before uploading. |
| `BMW_COMPOSE_TIMEOUT` | 10x the video length, at least 300 | Seconds before a single ffmpeg run is killed (protects against a hung hardware encoder). |
| `BMW_COMPOSE_MAX_FAILURES` | `3` | Give up composing a clip set after this many failed runs (`0` = never give up). |
| `BMW_INCOMPLETE_RUNS` | `2` | Archive runs an unfinished clip may stay unchanged before it's uploaded as it is. `1` uploads unfinished clips straight away. |
| `BMW_GROUP_TOLERANCE` | `2` | Max seconds between the filename timestamps of cameras in one clip set. |

### Composite encoding (`bmwcam.py`)

| Variable | Default | Effect |
|---|---|---|
| `BMW_COMPOSE_ACCEL` | `auto` | `rkmpp`, `rkmpp-enc`, `software` or `auto` (best available). |
| `BMW_COMPOSE_ALLOW_SOFTWARE` | `false` | Let the archive step use libx265 when there's no hardware encoder. |
| `BMW_COMPOSE_LAYOUT` | `Front,Rear;Left,Right` | 2x2 order, rows separated by `;`. Must use each camera once. |
| `BMW_COMPOSE_TILE` | `960x540` | Per-camera tile size, or `native` (largest input size). Sizes are rounded down to even numbers. |
| `BMW_COMPOSE_FPS` | first camera's rate | Output frame rate. |
| `BMW_COMPOSE_BITRATE` | `8M` | `hevc_rkmpp` bitrate. |
| `BMW_COMPOSE_CRF` | `26` | libx265 quality. |
| `BMW_COMPOSE_X265_PRESET` | `ultrafast` | libx265 preset. |
| `BMW_COMPOSE_AUDIO` | `true` | Copy audio (as 96 kbit/s AAC) from the first camera that has it. |
| `BMW_COMPOSE_EXTRA_ARGS` | empty | Extra ffmpeg output options, shell-quoted. |
| `BMW_FFMPEG`, `BMW_FFPROBE` | `ffmpeg`, `ffprobe` | Binaries to use. |
| `BMW_FFMPEG_LOGLEVEL` | `error` | ffmpeg `-loglevel`. |

### Logging

| Variable | Default | Effect |
|---|---|---|
| `BMW_LOG_FILE` | `/mutable/bmw.log` | Where the detailed BMW and upload log goes (see [The BMW log](#the-bmw-log)). |
| `BMW_LOG_MAX_BYTES` | `2000000` | Once the log is bigger than this, only its newest half is kept. |

### Probe (`bmw_probe.py`)

| Variable | Default | Effect |
|---|---|---|
| `BMW_PROBE` | `false` | Start the probe at boot. |
| `BMW_PROBE_INTERVAL` | `5` | Seconds between snapshots. |
| `BMW_PROBE_SAVE_PARTIALS_MB` | `0` | Space for copies of in-progress files. |
| `BMW_PROBE_DIR` | `/backingfiles/bmwprobe` | Where sessions and the work snapshot go. |

Probe sessions are never deleted automatically. They live on
`/backingfiles`, which is shared with snapshots, so clean them up
(`rm -rf /backingfiles/bmwprobe/sessions/<id>`) once you've copied them off.

## The BMW log

`/mutable/bmw.log` (the **BMW Log** tab under Logs in the web UI, and a
section of the diagnostics output) has more detail than `archiveloop.log`
about every step that touches BMW footage and uploads. Each line is
`<date>: <source>: <message>`, where source is:

| Source | What it logs |
|---|---|
| `archiveloop` | Archive run start and end with the main settings and total time, archive list counts, how long compose-list took, what was held back or pruned (`BMW_ARCHIVE_RAW=false`), upload start, end and failure, which composites were uploaded, and how many raw clips were marked archived. |
| `snapshot` | BMW clips on the car's drive at each snapshot, and how many are new. |
| `bmwcam` | compose-list's settings and candidates. For each clip set, whether a live composite was used, waited for or missing. When it's missing it gives the reason, e.g. `no live composite (bmwlive.py isn't running (no hardware encoder, or it stopped)); composing it at archive time`. It also logs each camera's input, the ffmpeg command and its result, the encode speed, and a summary of what is uploaded raw or held back and why. |
| `bmwlive` | Recordings seen and cameras joining, progress spooling every `BMW_LIVE_PROGRESS_SECONDS`, the encoder's inputs and command, encode progress, results, recordings it skips or leaves to the archive step, and clock resets from new recordings ("time updated"). |
| `upload` | For each upload (clips, BMW composites, trigger files): the number of files and their size, then the time taken, how many were uploaded, the average speed, and anything left on the device. For rsync-based modules it also shows rsync's transfer stats and each file sent (`>f+++++++++ <path>`). rsync errors appear here too. |
| `freespace`, `cleanup` | Composites and snapshots deleted to make room (with a warning if a composite wasn't uploaded yet), and recordings deleted from the car's drive after archiving. |

```bash
grep -E 'no live composite|upload:.*(done|FAILED)' /mutable/bmw.log | tail
```

## Troubleshooting

| Symptom | Check |
|---|---|
| No `BMWClips` folder in `/mutable/TeslaCam` | `bmwcam.py scan /backingfiles/snapshots/snap-*/mnt/` (as root). If nothing is listed, the file names don't match the expected pattern; check what the car actually writes. |
| "no hardware HEVC encoder" in `archiveloop.log` | `bmwcam.py doctor`. Missing `/dev/mpp_service` means a non-vendor kernel; missing `hevc_rkmpp` means the distro ffmpeg is in use, so run `tools/install-ffmpeg-rockchip.sh`. |
| "holding it back" / "Holding back N BMW file(s)" | The file wasn't a finished MP4 in the snapshot. Normal while the car is recording; it's picked up on a later run. `bmwcam.py inspect -v <file>` shows whether `moov` is missing. |
| "failed N time(s) before" | That set has hit `BMW_COMPOSE_MAX_FAILURES`. Fix the cause, then delete its entry from `/mutable/bmw_state.json` to retry. |
| "ffmpeg timed out" | The encoder hung or is far slower than expected. Run `bmwcam.py doctor`; raise `BMW_COMPOSE_TIMEOUT` if encoding is just slow. |
| Composites pile up in `/backingfiles/bmw_composed` | They are deleted only after a successful upload. Check the archive module's errors in `archiveloop.log`, and the `upload:` lines in `bmw.log`. |
| Recordings are composed at archive time although bmwlive is enabled | The `no live composite (<reason>)` lines in `bmw.log` say why, and the `bmwlive:` lines before them show what bmwlive did with that recording. |
| Uploads are slow | The `upload: ... done after Ns: ..., ~X MB/s` lines in `bmw.log` show the time and speed of each upload. |
