# Board stats

Dashcam USB records the board's own health: how busy the CPU and the video
encoder are, temperatures, how long disk requests wait, memory, and so on.
The web UI's **Board** tab shows the figures live and for the last week. It's
for spotting overheating, a slow SD card or an encoder that can't keep up,
and for matching those against what the car was doing.

## The Board tab

* **Time range:** Live (the last 10 minutes, a sample every second, updated
  every second), 15 min, 1 h, 3 h, 24 h or 7 d. These use the recorded rows,
  one every 5 s; the longer ones are averaged down to at most 720 points (the status line shows how many seconds each point covers) and
  refresh every 30 s (every 2 minutes for 24 h and 7 d).
* **Tiles** at the top show the newest values: CPU and I/O wait, load,
  hottest sensor, video encoder (the busier of its MPP counters), slowest disk's wait time, memory, and
  whether the car has the drive.
* **Charts**, one per kind of value. Hover (or touch) a chart for the values
  at that moment. The line on every chart follows, and each legend shows its
  values. Click a legend entry to hide or show that line. The shaded parts
  are times the car had the USB drive attached. Gaps in the lines are times
  the board was off.

## What's recorded

Each source is checked for when the recorder starts. Anything a board or
kernel doesn't have is left out (and noted once in `archiveloop.log`), so
the same script works on a Radxa Zero 3W, a Raspberry Pi or a PC.

| Chart | Values | From |
|---|---|---|
| CPU usage | total, user, system + IRQ, **I/O wait**, busiest core | `/proc/stat` |
| Load average | 1, 5 and 15 min, tasks blocked on I/O (D state); dashed line = number of cores | `/proc/loadavg`, `/proc/stat` |
| Temperature | every thermal zone (SoC, GPU, CPU, ...) | `/sys/class/thermal` |
| Video encoder | Rockchip MPP encoder load and busy time (`rkvenc`, `vepu`), ffmpeg's CPU use | `/proc/mpp_service/load`, `/proc/PID/stat` |
| Other accelerators | MPP decoders, JPEG and deinterlacer, RGA load, devfreq load (GPU, memory bus, NPU). Blocks at 0 the whole time are listed under the chart instead of drawn | `/proc/mpp_service/load`, `/proc/rkrga/load` or `/sys/kernel/debug/rkrga/load`, `/sys/class/devfreq/*/load` |
| Time stalled waiting (PSI) | share of time tasks waited for CPU, I/O (some / all tasks) and memory | `/proc/pressure/*` |
| Disk busy, Disk wait, Disk throughput, Disk requests | iostat's `%util`, `await` (ms per request), MB/s read and written, requests per second, for each physical disk | `/proc/diskstats` |
| Memory | RAM and swap used | `/proc/meminfo` |
| Data waiting to be written | dirty and writeback page cache | `/proc/meminfo` |
| Space used | `/backingfiles`, `/mutable`, `/`, `/tmp` | `statvfs` |
| Network | kB/s in and out, each physical interface | `/proc/net/dev` |
| Clock speed | CPU (per cpufreq policy), devfreq devices; Pi: H.264 block | cpufreq, devfreq, `vcgencmd` |
| Fan, Voltage | fan speed; Pi core voltage | hwmon, `vcgencmd` |
| (tiles, shading) | car has the drive (USB gadget configured); Pi throttling flags | `/sys/class/udc/*/state`, `vcgencmd get_throttled` |

### Video encoder load

* **Radxa Zero 3W / Rockchip (vendor kernel):** the MPP driver counts how
  busy each video block is, but only once `/proc/mpp_service/load_interval`
  is set. The recorder sets it to 1000 ms when it starts (if it was 0) and
  puts the old value back when it stops. "load" is the share of time the
  encoder had work queued, "busy" the share it was running. `rkvenc` is the
  H.264/H.265 encoder the composites use; RGA does the scaling. The
  devfreq "load" of the video blocks isn't recorded: on the RK3566 it reads
  100 % even while they're idle. Only their clock is.
* **Raspberry Pi 4 and earlier:** there's no load counter. The H.264 block's
  clock (Clock speed chart) and ffmpeg's CPU use stand in.
* **Anything else:** ffmpeg's CPU use (as a share of all cores), which is
  also what a software encoder costs.

### Checking a board

To see what a board provides, run:

```bash
sudo /root/bin/boardstats.py probe
```

It lists the sources found and prints one sample. If a value you expect is
missing, these show what the kernel offers:

```bash
ls /proc/mpp_service /sys/class/devfreq /sys/class/thermal; cat /proc/mpp_service/load_interval /proc/mpp_service/load /sys/class/devfreq/*/load
```

## Where it's kept

The recorder takes a sample every second (`BOARD_STATS_LIVE_INTERVAL`) for
the Live view. Every 5 s (`BOARD_STATS_INTERVAL`) the samples since the last
row become one recorded row: each value is their average, except the
status flags (car attached, Pi throttling), which count if they were set in
any of them. Only the rows go to the SD card. The Pi's `vcgencmd` values are
read once per row rather than every second, since each read starts three
processes.

| File | What |
|---|---|
| `/tmp/board_stats/live.json` | The last 10 minutes of samples and 15 minutes of rows, rewritten every second (RAM, so no SD card writes) |
| `/mutable/board_stats/YYYY-MM-DD.csv` | Every row of a day (UTC), appended once a minute |
| `/mutable/board_stats/YYYY-MM-DD.csv.gz` | Earlier days, gzipped |

Rows are written once a minute rather than every 5 s to keep SD card
writes down. A power cut loses at most the last minute. Each file starts
with a header line (`t,cpu,iowait,...`; `t` is Unix time). A new header
appears whenever the set of values changes (after a restart, say), so the
files read fine in a spreadsheet or with `zcat`.

A day is roughly 3-4 MB before compression and under 1 MB after, so a week
fits well within `BOARD_STATS_MAX_MB`.

The board has no real-time clock. Until it sets its clock (from the network,
when the archive server can be reached), samples carry whatever time the
board thinks it is. They can turn up at odd places in the history until the
clock is right.

## Settings

Settings tab → System → Board stats, or in the config file:

| Variable | Default | Meaning |
|---|---|---|
| `BOARD_STATS` | `true` | Record board stats |
| `BOARD_STATS_INTERVAL` | `5` | Seconds between recorded rows (what's kept on the SD card) |
| `BOARD_STATS_LIVE_INTERVAL` | `1` | Seconds between samples for the Live view (at most `BOARD_STATS_INTERVAL`) |
| `BOARD_STATS_KEEP_DAYS` | `7` | Delete history older than this |
| `BOARD_STATS_MAX_MB` | `50` | Then delete the oldest days while the history is bigger than this |

They're read when archiveloop starts, so restart the service (the Settings
tab offers it) after changing them.

## How it fits together

* `run/boardstats.py run` is started by `archiveloop` (restarted 30 s after
  it stops, unless `BOARD_STATS=false`). Its messages go to `archiveloop.log`.
* `www/html/cgi-bin/boardstats.sh` runs `boardstats.py web` through sudo:
  `?since=EPOCH` gives live samples newer than EPOCH, and
  `?minutes=N&points=P` gives recorded rows averaged to at most P points.
  The Live view asks every second, so while it's open the board starts
  Python once a second to answer. Both
  answer with the columns, each column's label, unit and chart, and the
  samples.
* `www/html/js/boardstats.js` draws the tab. `tools/dev_webui.py` serves it
  with a fake board (`boardstats.FakeBoard`) for development.
