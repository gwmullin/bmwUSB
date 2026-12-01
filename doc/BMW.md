# BMW Drive Recorder support

bmwUSB adapts teslausb to the BMW Drive Recorder, running on a Radxa Zero 3W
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
* Matching is case-insensitive. Files can be anywhere on the drive.

Files of the same type whose timestamps are within 2 seconds of each other
(`BMW_GROUP_TOLERANCE`) form one *clip set*.

## What happens on archive

1. `make_snapshot.sh` links every BMW clip in the snapshot into
   `/mutable/TeslaCam/BMWClips/<type>/<date>/`, next to the Tesla folders.
2. `archiveloop` picks up `BMWClips/*` like SavedClips (`ARCHIVE_BMWCLIPS`).
3. Before uploading, `bmwcam.py compose-list` re-encodes each clip set into a
   single H.265 video in `/backingfiles/bmw_composed/`, uploaded to
   `BMWComposed/<type>/<date>/<stamp>_<type>_Composite.mp4`.
4. Raw clips are uploaded too unless `BMW_ARCHIVE_RAW=false`. In that case a
   raw clip is marked archived once its composite has been uploaded.
5. When space is low after archiving, archived BMW clips on the car's drive
   are deleted oldest first, like Tesla clips.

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
(by its filename timestamp) is delayed by that amount, and audio comes from
the first camera that has an audio track. Output is tagged `hvc1` with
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

If the recording's composite hasn't been uploaded yet, a **Combined video**
link opens it from `/BMWComposed/` on the board. Archiving removes uploaded
composites from the board, so after a successful upload that link goes away
and the composite is only on your archive server.

The list comes from `cgi-bin/bmwclips.sh`, which runs `bmwcam.py weblist`.
That reads each clip's length from its MP4 header and caches the result in
`/tmp/bmwcam_durations.json`, since snapshot files never change.

Raw clips are also browsable as plain files at `/TeslaCam/BMWClips/`.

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

Either set it to start at boot (in `teslausb_setup_variables.conf`):

```
export BMW_PROBE=true
export BMW_PROBE_INTERVAL=5
export BMW_PROBE_SAVE_PARTIALS_MB=2000
```

or start it by hand over SSH (for example via the teslausb Wi-Fi AP):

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
