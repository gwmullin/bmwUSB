# Vehicle telemetry (OBD-II)

With an OBD-II dongle plugged into the car, Dashcam USB records vehicle data
(speed, RPM, throttle, accelerator pedal, ...) next to each BMW Drive
Recorder recording. Telemetry goes into a **sidecar file** next to the
composite, so the video itself is left alone. You can still have chosen
values **burned into** the composite as well.

See [BMW.md](BMW.md) for composites and [LiveTranscoding.md](LiveTranscoding.md)
for how they're made while driving.

## What you need

* An **ELM327-compatible OBD-II dongle**. Any of these work:
  * Bluetooth Classic (SPP), the most common kind: cheap "ELM327 v1.5"
    dongles, Vgate iCar 2 Bluetooth, OBDLink LX/MX+, Veepeak, Konnwei.
    Entered as `bt:AA:BB:CC:DD:EE:FF`.
  * Bluetooth Low Energy: OBDLink CX, Vgate iCar Pro BLE, and other BLE
    ELM327 dongles. Entered as `ble:AA:BB:CC:DD:EE:FF`. These use the
    [bleak](https://github.com/hbldh/bleak) Python module.
  * Wi-Fi dongles: `tcp:192.168.0.10:35000`, if the board can join the
    dongle's network.
  * USB dongles: `/dev/ttyUSB0`.
* Bluetooth on the board. Setup installs `bluez` and `python3-bleak`
  (unless `BMW_OBD=false`).
  On a Radxa Zero 3W check that `bluetoothctl list` shows a controller; if
  it doesn't, the board's Bluetooth needs enabling in its overlays first.
  Scan checks this first and says what's missing instead of returning an
  empty list.

## Setting it up

1. Plug the dongle in and switch the ignition on.
2. In the web UI open **Settings → Vehicle telemetry → Data collection**.
3. Press **Scan**. Likely OBD dongles are highlighted, and Bluetooth LE
   ones are marked "· BLE". Click one to fill in the **Dongle** field
   (`bt:...` or `ble:...`). A dongle that does both Classic and LE shows as
   BLE; either prefix then works.
4. If the dongle needs pairing: Classic dongles are paired with **Pair** and
   their PIN (usually `1234` or `0000`). Unencrypted BLE dongles need no
   pairing. Encrypted BLE dongles like the **OBDLink CX** pair by themselves
   once they're saved as the dongle: the logger keeps a pairing agent ready
   while the dongle has no bond, and answers its passkey request (`123456`,
   see `BMW_OBD_BLE_PASSKEY`). The CX only asks in the first 5 minutes after
   it's powered on, and a BMW's OBD port stays powered with the car off, so
   unplug it, wait a few seconds and plug it back in; the logger pairs it
   within a minute. **Pair** does the same thing on demand (see
   [Bluetooth LE pairing](#bluetooth-le-pairing)).
5. Tick what to **Record**, and optionally what to **Burn into video**,
   then press **Save** (the one in the Data collection card: these settings
   are kept apart from the settings file). The badge turns **Connected**
   within a few seconds, and the values show on the **OBD** tab.

Settings take effect immediately (no reboot) and apply to recordings from
then on. They're kept in `/mutable/bmw_obd.json`.

## The OBD tab

The **OBD** tab shows the recorded values the way the Board tab shows the
board's health: tiles with the newest values, and a chart per kind of value
(speed, engine speed, pedals and load, temperatures, ...) on one time axis,
with a shared crosshair. **Live** shows the last 10 minutes, one point per
second, updated every second; 15 min to 7 d show the log averaged down to at
most 720 points. The estimated braking is shaded on every chart.

Only recorded values are logged, so only they are charted. The charts read
the same log files the sidecars are cut from (`/backingfiles/bmw_obd/`, kept
for `BMW_OBD_KEEP_DAYS`). For the longer ranges a summary of each finished
log file (5 s averages) is cached next to it as `obd_*.sum.json`, and
deleted with it.

## What gets recorded

| Value | OBD-II PID | Read |
|---|---|---|
| Vehicle speed | 010D | every round |
| Engine RPM | 010C | every round |
| Throttle position | 0111 | every round |
| Accelerator pedal | 0149 | every round |
| Braking (estimated) | from speed | every round |
| Engine load | 0104 | every round |
| Manifold pressure | 010B | every round |
| Air flow (MAF) | 0110 | every round |
| Timing advance | 010E | every round |
| Fuel rate | 015E | every second |
| Coolant / oil / intake temperature | 0105 / 015C / 010F | every 5 s |
| 12 V battery voltage | 0142 | every 5 s |
| Outside temperature, fuel level | 0146 / 012F | every 10 s |
| Barometric pressure | 0133 | every 30 s |
| High-voltage battery voltage and current | 019A | every second |
| High-voltage battery power | from voltage x current | every second |
| High-voltage battery charge | 015B | every 10 s |
| Odometer | 01A6 | every minute |

A round is every value due, one request each, at most 10 per second
(`BMW_OBD_INTERVAL`). A typical Bluetooth dongle answers 10-20 requests a
second, so with the default selection each value is updated a few times a
second. Record fewer values for faster updates. Values the car doesn't
report are marked "(not reported by this car)" on the settings card once
the dongle has connected.

**Electric and hybrid cars:** most of the values above are for combustion
engines, and an electric car reports few of them (often only speed,
accelerator pedal, 12 V voltage and outside temperature). The last rows of the
table are the standard OBD-II values for electric and hybrid cars. They're
optional in the standard, so whether a car reports them varies; the settings
card shows which ones yours does once the dongle has connected.

* Voltage and current come from one request (019A), so recording both costs
  no more than one. Its answer is longer than one CAN frame; bmwobd joins the
  frames. The layout used (voltage in 1/64 V, current in signed 0.1 A) is the
  SAE one, but hasn't yet been checked against a real car. If the voltage
  doesn't look like your pack's (around 350-450 V on most BMWs), it's wrong.
* Power is voltage x current, in kW. Driving and regenerative braking (or
  charging) have opposite signs.
* Battery charge is the standard's "hybrid battery pack remaining life", the
  battery management's state of charge. It can differ a little from the
  dashboard figure.

Detailed battery and drivetrain data (cell voltages and temperatures, motor
temperatures, charging power) is only available through BMW's own
diagnostic requests, which bmwobd doesn't send.

**Brakes:** standard OBD-II has no brake pedal or brake pressure signal; on
BMWs those are only available through manufacturer-specific diagnostics.
"Braking (estimated)" is on while the car slows faster than
`BMW_OBD_BRAKE_DECEL` km/h per second (default 5) with the accelerator
released.

## The files

For a recording `2026-10-07_08-27-18_Manual`, next to its composite in
`BMWComposed/Manual/2026-10-07/`:

| File | What it's for |
|---|---|
| `2026-10-07_08-27-18_Manual_Telemetry.json` | All recorded values, for the web viewer's overlay or your own tools |
| `2026-10-07_08-27-18_Manual_Composite.srt` | The values as subtitles. VLC and most players show it automatically with the composite. Turn off with "Subtitle file (.srt)". |

The sidecars are written when the composite is (live, or at archive time).
A recording that has no composite (no encoder, or `BMW_COMPOSE=false`) still
gets them at archive time. They're uploaded with the composites and deleted
with them when space runs low.

Changing what's recorded doesn't change sidecars that already exist: they
keep what was recorded at the time. The `.srt` of recordings still on the
board follows the settings, though: at the next archive run it's rewritten
in the new units, or removed if "Subtitle file (.srt)" is off. Copies that
were already uploaded stay as they are.

The JSON format:

```json
{
  "version": 1,
  "stamp": "2026-10-07_08-27-18", "type": "Manual",
  "start": 1791386838.0, "start_local": "2026-10-07T08:27:18", "duration": 64.0,
  "fields": [{"key": "speed", "label": "Vehicle speed", "unit": "km/h", "decimals": 0,
              "imperial": {"unit": "mph", "factor": 0.621371, "offset": 0}, ...}, ...],
  "columns": ["t", "speed", "rpm", "braking"],
  "samples": [[0.04, 42, 2310.5, 0], [0.31, 43, null, 0], ...]
}
```

`t` is seconds from the start of the recording, which is also the
composite's time 0. Values are always metric. `null` means "not read in
this round", not "zero".

## Burn-in

Values ticked **Burn into video** are drawn onto the composite with ffmpeg's
`ass` filter (libass), in a box in the chosen corner, using the chosen units.
"BRAKE" is shown in red.

* **Composed at archive time:** drawn during the normal encode, at no extra
  cost.
* **Composed live:** the live encode starts before the telemetry for the
  rest of the recording exists, so once the composite is finished bmwlive
  encodes it once more with the values drawn in, using the same encoder
  slot as live composing. The archive step waits for this like it waits for
  any live composite. If the burn-in fails, the composite is kept without it.
* A composite that was made without burn-in (e.g. before you turned it on)
  gets it at the next archive run, if it hasn't been uploaded yet.

Burn-in needs ffmpeg with libass: Debian's ffmpeg has it. For the hardware
build, `tools/install-ffmpeg-rockchip.sh` now builds with
`--enable-libass`; if you built it before this, run it again.
`ffmpeg -filters | grep ' ass '` shows whether it's there. Without it the
values are only in the sidecar, and `bmw.log` says so.

## Overlay in the web viewer

When a recording has telemetry, the Viewer shows a **Telemetry: On/Off**
button. The overlay (speed and RPM, BRAKE, bars for percentages, and the
other values) follows playback and seeking in both Multi-View and Composed
mode. The choice is remembered by the browser. The units follow the
setting under Settings → Vehicle telemetry.

## How Bluetooth LE dongles are reached

A BLE dongle has no serial port. It offers a GATT service with one
characteristic that commands are written to and one that sends the answers
as notifications. bmwobd connects with bleak and picks the service that has
both. Services that OBD dongles commonly use (`FFF0`, `FFE0`, `18F0`) are
preferred, and the device's standard services are skipped. Commands are
sent in 20-byte pieces. Write-without-response is used where offered. The
characteristics chosen are logged in `bmw.log` ("BLE ...: writing to ...").
Everything above that layer (the ELM327 commands, logging, sidecars,
burn-in) is the same as for Classic dongles.

## Bluetooth LE pairing

Encrypted BLE dongles don't pair through a plain Bluetooth "pair" request.
The OBDLink CX, per its vendor notes, starts pairing when a client
subscribes to its `FFF1` notifications or writes to `FFF2`: it demands
encryption, BlueZ starts pairing by itself, and asks the default *pairing
agent* for the passkey. The CX only bonds in the first 5 minutes after
power-on, and its passkey is `123456`.

So bmwobd has its own agent (`run/bmwpair.py`, an `org.bluez.Agent1` on the
system bus, through the `dbus-fast` module that comes with bleak):

* **The logger** runs it whenever its BLE dongle has no bond stored in
  `/var/lib/bluetooth`. It answers only for that dongle (`KeyboardOnly`,
  passkey `BMW_OBD_BLE_PASSKEY`) and turns the adapter's *Pairable* on
  (without it BlueZ pairs but doesn't keep the keys). Its normal connection
  attempts (connect, subscribe, send `ATZ`) are exactly what makes the dongle
  ask, so a freshly plugged-in dongle pairs on the first attempt. While the
  dongle needs pairing the logger retries every 15 s at most, so it's caught
  in its 5-minute window. Once the bond is saved the agent is unregistered.
* **Pair** (Data collection card, or the Bluetooth list on the Settings tab)
  pauses the logger and does the same in one go: register the agent,
  connect, subscribe, ask the dongle `ATI`, then check the dongle answered
  *and* the bond's long-term key was saved. A bond that works is left alone.
  If the dongle refuses a saved bond (it was reset, or paired elsewhere), that
  bond is removed and pairing is tried once more.

### Starting over

**Forget** (next to Pair) deletes the board's pairing with the dongle in the
Dongle box, so it pairs from scratch: afterwards unplug the dongle and plug
it back in, and the logger pairs it again by itself (or press Pair). The
logger is paused while it runs. From a shell:

```bash
sudo /root/bin/bmwobd.py bt-forget                 # the configured dongle
sudo /root/bin/bmwobd.py bt-forget --mac AA:BB:CC:DD:EE:FF
sudo /root/bin/bmwobd.py bt-forget --all           # every paired device (asks first)
```

`--all` also forgets phones and anything else paired with the board, and
bonds left in `/var/lib/bluetooth` that bluetoothd no longer lists. This
only clears the board's side: the dongle keeps its own record of the
pairing.

### When pairing fails

Every attempt on an unpaired dongle is recorded in detail: each step bmwobd
takes, every question BlueZ asks the agent, every change BlueZ reports for
the dongle (Connected, Paired, Bonded, ServicesResolved...), and an HCI
capture (`btmon`, kept in `/tmp` until needed). When the attempt got as far
as the dongle but didn't pair, bmwobd keeps the items below. A dongle that is
already paired gets the same treatment when two connections in a row reach it
but fail before its ELM327 answers (the second one runs with an HCI capture),
since a saved bond doesn't mean the dongle accepts it. Either way, the
**Diagnostics** report also lists the logger's last dozen connection attempts
(when, the result, the last step each reached) and its latest lines in the BMW
log, so it shows what happened even when no report was kept.

bmwobd keeps:

* the pairing log in `/mutable/bmw.log` (lines starting `pairing debug`,
  shown under Logs → BMW Log) and in the system log (`journalctl -t bmwobd`);
* a report in `/backingfiles/bmw_obd/pairing/pair_<time>_<dongle>.txt`
  (`BMW_OBD_PAIR_DIR`): the pairing log, the highlights of the HCI capture
  (connections, encryption, SMP pairing, ATT errors, disconnect reasons), and
  a probe of the Bluetooth setup: adapter state (`bluetoothctl show`,
  `btmgmt info`), BlueZ, kernel, bleak and dbus-fast versions, whether
  `/var/lib/bluetooth` is mounted and writable, what's stored for the dongle,
  `main.conf`, and the bluetoothd and kernel logs;
* next to it, the whole decoded capture (`.btmon.txt`) and the raw one
  (`.btsnoop`, for Wireshark).

Keys are never written to reports or logs (they're redacted); the raw
`.btsnoop` does contain them, so it's readable by root only. The newest 10
reports are kept. The logger writes one at most every 30 minutes
(`BMW_OBD_PAIR_REPORT_MINUTES`), plus the first after it starts or the
dongle changes; failures with the dongle asleep (not found) aren't reports.

**Diagnostics** (next to Pair) shows the latest report and a fresh probe,
ready to copy. On the command line:

```bash
sudo /root/bin/bmwobd.py bt-probe              # probe the setup for the configured dongle
sudo /root/bin/bmwobd.py bt-probe --scan 10    # ...and listen for its advertising
sudo /root/bin/bmwobd.py bt-probe --latest     # ...with the latest failure report
ls -l /backingfiles/bmw_obd/pairing/
```

The Diagnostics tab (`setup-dashcam-usb diagnose`) includes the probe and the
latest report too.

## Timestamps and the clock

The board has no real-time clock: after a boot its clock is wherever it was
last saved, until bmwlive sets it from the car's first new recording (see
[LiveTranscoding.md](LiveTranscoding.md#clock-from-the-car)). bmwobd logs
each sample with both the wall clock and the time since boot. When a sidecar
is made, every sample of a boot is placed using the newest clock reading of
that boot, so samples logged before the clock was set still line up with
the video.

## Settings

The web UI covers everything you'd normally change. In
`dashcam-usb_setup_variables.conf`:

| Variable | Default | Meaning |
|---|---|---|
| `BMW_OBD` | `true` | Run the telemetry logger. It idles until a dongle is set. `false` also skips installing bluez. |
| `BMW_OBD_DEVICE` | empty | Dongle to use until one is set in the web UI |
| `BMW_OBD_INTERVAL` | `0.1` | Minimum seconds between rounds of requests |
| `BMW_OBD_BRAKE_DECEL` | `5` | km/h per second of slowing that counts as braking |
| `BMW_OBD_KEEP_DAYS` | `30` | Delete raw telemetry logs older than this |
| `BMW_OBD_MAX_MB` | `500` | ...and keep them under this size |
| `BMW_OBD_BLE_WRITE`, `BMW_OBD_BLE_NOTIFY` | found automatically | GATT characteristic UUIDs a BLE dongle takes commands on and answers on. Only needed if it isn't found (see below). |
| `BMW_OBD_BLE_PASSKEY` | `123456` | Passkey the logger's pairing agent gives a BLE dongle that asks (1-6 digits) |
| `BMW_OBD_PAIR_DIR` | `/backingfiles/bmw_obd/pairing` | Failed-pairing reports and HCI captures |
| `BMW_OBD_PAIR_REPORT_MINUTES` | `30` | The logger keeps at most one failed-pairing report this often |
| `BMW_OBD_CONFIG` | `/mutable/bmw_obd.json` | Settings file the web UI writes |
| `BMW_OBD_DIR` | `/backingfiles/bmw_obd` | Raw telemetry log |

## Troubleshooting

```bash
sudo /root/bin/bmwobd.py status          # state, error, latest values
grep bmwobd: /mutable/bmw.log | tail     # connects, errors, settings changes
ls -l /backingfiles/bmw_obd/             # one log file per hour of driving
```

| Symptom | Check |
|---|---|
| Scan: "no Bluetooth adapter" | The kernel has no `hci` device (`ls /sys/class/bluetooth`). The Bluetooth chip needs its driver, firmware or loader service, or enabling in the board's overlays. |
| Scan: "bluetoothd isn't running" | The message includes `systemctl status bluetooth`. `status=238/STATE_DIRECTORY` means `/var/lib/bluetooth` is a link into `/mutable`, which systemd refuses (older setups made it one); re-run setup, which bind-mounts it instead. |
| Scan: "doesn't see the adapter" / "hardware switch" | `sudo btmgmt info`, `rfkill list`. A soft rfkill block is lifted automatically. |
| "No dongle set" | Pick one under Settings → Vehicle telemetry → Data collection and Save. |
| "Not connected": `Host is down` / `No route to host` | Dongle unpowered (ignition off), out of range, or another phone is connected to it. |
| OBDLink CX (BLE) won't pair or connect (`EOFError` / "dropped during setup") | It's BLE only and always encrypts, so it needs a bond. It accepts a new one only in the first 5 minutes after power-on, and a BMW's OBD port stays powered when the car is off (switching the ignition on doesn't reopen that window): unplug the dongle, wait a few seconds and plug it back in; the logger pairs it within a minute (passkey `123456`), or press **Pair**. Close phone apps that use it first. If it still fails, **Diagnostics** shows the report of what happened ([When pairing fails](#when-pairing-fails)). |
| "isn't paired and can't pair by itself" | The pairing agent can't run: install `python3-dbus-fast` (it comes with `python3-bleak`) and check bluetoothd is running. |
| "paired with the dongle but didn't save the bond" | `/var/lib/bluetooth` isn't writable or isn't the bind mount from `/mutable` (the report's "bond storage" section says which). Re-run setup. |
| "Not connected": `Permission denied` / `Connection refused` | Pair it (Pair button, PIN 1234 or 0000), or try channel 2: `bt:AA:BB:CC:DD:EE:FF@2`. |
| BLE: "need the bleak Python module" | `sudo apt-get install python3-bleak` (setup does this). |
| BLE: "couldn't find the dongle's data characteristics" | The message lists the dongle's characteristics. Set `BMW_OBD_BLE_WRITE` to the one that takes commands (write) and `BMW_OBD_BLE_NOTIFY` to the one that answers (notify). |
| BLE: "was not found" / connection timeouts | The dongle is asleep or already connected to a phone app (BLE dongles take one connection at a time). Close the app or turn the phone's Bluetooth off. |
| "the car doesn't answer OBD requests" | Ignition off, or the car's OBD port is asleep. Switch the ignition on. |
| Connected but a value never appears | The car doesn't report that PID (marked on the card). |
| No `_Telemetry.json` for a recording | The logger wasn't connected during it (`bmw.log`), or nothing is ticked under Record. |
| Values are shifted in time | The board's clock was wrong and nothing set it during that boot. Check `TIME_ZONE` and `BMW_SET_CLOCK` ([LiveTranscoding.md](LiveTranscoding.md#clock-from-the-car)). |
| Burn-in missing | `bmw.log` says why: no libass in ffmpeg, no telemetry, or the composite was already uploaded. |

## Testing without a car

bmwobd includes a fake ELM327 that "drives" in a loop (pull away, cruise,
brake, stop):

```bash
run/bmwobd.py emulate --port 35000 &
BMW_OBD_CONFIG=/tmp/obd.json BMW_OBD_DIR=/tmp/obdlog BMW_OBD_STATUS=/tmp/obd_status.json \
  BMW_OBD_DEVICE=tcp:127.0.0.1:35000 run/bmwobd.py run
```

On the board, put `tcp:127.0.0.1:35000` in the web UI's Dongle field while
`bmwobd.py emulate` runs. `python3 tests/test_bmwobd.py` runs the unit
tests, including the daemon against the emulator; `tools/dev_webui.py`
serves the web UI with a mock dongle and a sample sidecar.
