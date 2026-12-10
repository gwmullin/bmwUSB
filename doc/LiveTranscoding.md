# Live transcoding of BMW recordings

`run/bmwlive.py` builds each BMW Drive Recorder recording's multi-camera
composite **while the car is still recording it**, so it's ready by the time
the car gets home. Without it, every recording from a drive is encoded only
once the board reaches the archive server: a 21-minute drive meant 12 minutes
of encoding after arriving, while the car might already be cutting USB power.

See [BMW.md](BMW.md) for the composites themselves and
[Architecture.md](Architecture.md) for how archiving works.

## Why it's possible: how the car writes

Measured with `bmw_probe.py` on a real drive (Dec 2026):

| Finding | Consequence |
|---|---|
| Each camera is a **fragmented MP4**: `ftyp`, `moov` (no samples), a `moof`+`mdat` fragment about every second, and an `mfra` box at the end | Every fragment can be decoded as soon as it lands |
| `mfra` is only there once the recording is finished | Reliable end-of-recording signal |
| The directory entry's size is updated about every **30 s** | New data becomes visible to the board in ~30 s steps; that's the latency floor |
| Free space falls exactly as the visible sizes grow | No data hidden past the recorded size |
| Snapshot + mount takes ~0.07 s | Polling every 5 s is cheap |
| H.264 1024x576 ~30 fps, ~5 Mbit/s per camera, video only | The RK3566 composes 4 cameras at ~1.8x realtime, so live encoding uses about half the encoder |
| The car cuts USB power whenever it's switched off | Work must survive being cut off and resume |

## How it works

```
cam_disk.bin ──reflink every 5 s──► snapshot (read-only mount)
                                        │ new complete moof+mdat fragments
                                        ▼
               /backingfiles/bmw_live/<stamp>_<type>/<file>.mp4   (one spool per camera,
                                        │                          byte-exact prefix of the car's file)
                       feeder thread per camera, FIFO
                                        ▼
                   ffmpeg (xstack, MPP/RGA) ──► composite.partial.mp4
                                        │ all cameras finished
                                        ▼
        /backingfiles/bmw_composed/BMWComposed/<type>/<date>/<stamp>_<type>_Composite.mp4
                                        │
                     archiveloop uploads it when the car gets home
```

1. **Polling.** Every `BMW_LIVE_INTERVAL` seconds (default 5) bmwlive takes a
   copy-on-write snapshot of `/backingfiles/cam_disk.bin` and mounts it
   read-only. The image the car writes is never mounted. It groups the BMW
   files into recordings with the same rules as `bmwcam.py`. While the USB
   gadget has written nothing since the last snapshot (car parked, or not
   recording), no snapshot is taken, except one every 5 minutes as a safety
   net. After a slow snapshot it always waits at least half the interval
   before the next one. Pauses, resumes and snapshots slower than half the
   interval are logged in `bmw.log`.
2. **Spooling.** For each camera it appends the newly visible *complete*
   boxes to a spool file. A fragment's `moof` only goes in together with its
   `mdat`. The spool is always a byte-exact prefix of the car's file, so after
   a restart it just carries on from the spool's size.
3. **Encoding.** Once a recording's cameras have all shown up (none new for
   `BMW_GROUP_TOLERANCE` + 1 s), one ffmpeg starts, reading each spool through a
   FIFO fed by a thread. ffmpeg waits for the slowest camera, which keeps them
   in step. Cameras are aligned by the start times in their file names. It's
   the same filter graph as the batch composites
   (`bmwcam.build_command(live=True)`). The one difference is that a missing
   camera's tile is left to xstack's fill colour.
4. **Finishing.** A camera is finished when its `mfra` has been copied. A
   camera whose file stops growing for `BMW_LIVE_STALL_SECONDS` (default 90)
   without one also counts as finished, using what was written (a power cut
   mid-recording). When every camera is finished the feeds close, ffmpeg
   completes, and the result is checked (complete, length within 2 s of the
   inputs). It's then moved into `bmw_composed`, and the spools are deleted.
5. **Archiving.** At home, `bmwcam.py compose-list` finds the composite
   "already composed" and archiveloop uploads it straight away. If a recording
   is still being finished live (its lock is held), compose-list waits up to
   `BMW_LIVE_WAIT` seconds instead of encoding it a second time.

### Which recordings it handles

* Recordings that are **in progress** when first seen (no `mfra` yet).
* Recordings that **appear after bmwlive started**, even short ones that are
  already finished by the time the car updates the directory.
* Not recordings that were already finished before bmwlive started. Those are
  composed by `compose-list` at archive time, as before.

### When things go wrong

| Situation | What happens |
|---|---|
| Car switched off mid-recording | The board loses power too. On the next boot bmwlive resumes from the spools. The file never gets an `mfra`, so it's finished after `BMW_LIVE_STALL_SECONDS`, and the composite covers what was recorded. |
| Board loses power mid-encode | The partial output is discarded and the encode restarts from the spools. At ~1.8x it catches up. |
| Two recordings at once | One is encoded at a time. The other keeps spooling and catches up afterwards. |
| A camera appears late | The encode restarts with the full camera set. |
| ffmpeg fails | It's retried once. Then the recording is listed in `/backingfiles/bmw_live/.failed`, its spools are deleted, and `compose-list` composes it at archive time from the car's files. |
| Board too hot | Above `BMW_LIVE_MAX_TEMP` °C (default 80) the feeders pause, so ffmpeg idles, until the board is 5 °C cooler. |
| No hardware encoder | bmwlive logs it and exits. archiveloop doesn't restart it, and composites are built at archive time (or with `BMW_COMPOSE_ALLOW_SOFTWARE=true`, slowly). |

## Settings

In `dashcam-usb_setup_variables.conf`:

| Variable | Default | Meaning |
|---|---|---|
| `BMW_LIVE` | `true` | Run bmwlive (also needs `BMW_COMPOSE=true` and a hardware encoder) |
| `BMW_LIVE_INTERVAL` | `5` | Seconds between snapshots |
| `BMW_LIVE_STALL_SECONDS` | `90` | A camera file that hasn't grown for this long counts as finished. Keep it well above the car's ~30 s directory updates. |
| `BMW_LIVE_MAX_TEMP` | `80` | Pause live encoding above this CPU temperature (°C) |
| `BMW_LIVE_WAIT` | `300` | How long the archive step waits for a recording still being composed live |
| `BMW_LIVE_PROGRESS_SECONDS` | `60` | How often `bmw.log` gets a line with each recording's spooling and encoding progress |
| `BMW_SET_CLOCK` | `true` | Set the board's clock from each new recording's file name (see below) |
| `BMW_SET_CLOCK_TOLERANCE` | `30` | Leave the clock alone when it is already within this many seconds of the car's |

### Clock from the car

The car names each recording after its own clock when it starts it. When
bmwlive sees a recording appear that the car has just started (not one that
was already there when bmwlive started), it resets the board's clock to the
time in the file name: it writes that time to `/etc/fake-hwclock.data` and
runs `fake-hwclock load force`, so the time also survives a reboot (`date -s`
is used if fake-hwclock isn't installed). The file name is in the car's local
time, so set `TIME_ZONE` to match. Each reset is noted in `bmw.log` and
`archiveloop.log` as "time updated from the car's new recording", with the
old time and how far the clock moved.

The board has no real-time clock, and fake-hwclock otherwise only saves the
time at a clean shutdown, so after a power cut the clock would come back at
the last time it was set. While bmwlive is tracking or composing a recording
it therefore also writes the current time to `/etc/fake-hwclock.data` once a
minute (never moving the saved time backwards), so a power cut at the end of
a drive costs at most a minute.

The composite settings (`BMW_COMPOSE_LAYOUT`, `BMW_COMPOSE_TILE`,
`BMW_COMPOSE_BITRATE`, ...) apply to live composites too.

## Watching it

```bash
grep bmwlive: /mutable/bmw.log | tail -n 50
```

`/mutable/bmw.log` (the **BMW Log** tab in the web UI) has every bmwlive line:
what it saw, its progress, the ffmpeg commands, and its results. When the
archive step composes a recording itself, that log says why there was no
live composite. `archiveloop.log` has only the main bmwlive lines.

```bash
sudo /root/bin/bmwlive.py status
```

`status` lists recordings in progress, how many seconds of each camera have
been spooled, which are finished, and whether an encode is running. Each
recording's ffmpeg output is in `/backingfiles/bmw_live/<recording>/ffmpeg.log`
while it's in progress.

Spools take about as much space as the raw recording (~2.5 MB/s for four
cameras) until its composite is done.

## Testing without the car

`tools/bmw_fake_recorder.py --mode car` writes recordings the way the car
does: fragmented MP4 with ~1 s fragments and `mfra` at the end, in
`DriveRecorder/<stamp>_<type>_USB/`, in bursts (`--chunks`). `--cut-at 0.6`
stops part way to simulate a power cut. bmwlive can watch a plain directory:

```bash
BMW_COMPOSE_ALLOW_SOFTWARE=true BMW_COMPOSE_TILE=320x180 \
  run/bmwlive.py --root /tmp/live run --dir /tmp/cam --composed-root /tmp/composed --interval 1 --once &
tools/bmw_fake_recorder.py /tmp/cam --mode car --segment 20 --segments 1 --chunks 4
```

`python3 tests/test_bmwlive.py` runs the unit tests and a short end-to-end
recording.

Results on a development machine (software encoder, small tiles):

| Test | Result |
|---|---|
| 20 s, 4 cameras, written in 4 bursts | Composite ready ~1 s after the last data, 20.0 s long |
| 60 s, 4 cameras at 1024x576, 30 s bursts | 60.0 s composite, encode kept pace (56 s) |
| Power cut at 60% (no `mfra`) | 12.0 s composite of the 20 s recording, after the stall timeout |
| bmwlive killed with `kill -9` mid-encode, restarted | Resumed from spools, full 24.0 s composite |
| Two recordings at once | Encoded one after the other, both complete |
| Archive step during a live encode | Waited ~10 s, then found it "already composed" |
| ffmpeg failing | Retried once, then left to the archive step |

On the car, add the car's ~30 s directory-update delay. The hardware encoder
runs at ~1.8x realtime, so a composite should be ready within about a minute
of a recording ending.
