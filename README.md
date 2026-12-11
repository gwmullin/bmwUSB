# Dashcam USB

Dashcam USB turns a small single-board computer into a smart USB drive for a
car's dashcam: the car records to it as if it were a USB stick, and the board
keeps, combines, serves and archives the recordings.

It started as a fork of [teslausb](https://github.com/marcone/teslausb) (and
was called bmwUSB for a while; the GitHub repository still is) and adds
support for the **BMW Drive Recorder**, targeting the Radxa Zero 3W (RK3566):

- archives BMW Drive Recorder clips (`<date>_<time>_<type>_Camera_<position>.mp4`)
  grouped by event type and date
- combines the cameras of each BMW recording into a single H.265 video
  (2x2 grid or side by side), using the RK3566's hardware encoder, while the
  car is still recording
- includes a probe for recording how the car writes its files

teslausb's Tesla features (keep-awake, BLE pairing, TeslaCam folders, music,
light show and boombox drives) are still there as an optional integration,
used only when configured.

## Documentation

| Document | What it covers |
|---|---|
| [How Dashcam USB works](doc/Architecture.md) | Architecture, storage layout, the archive loop, and a reference of every component and the program that runs it |
| [BMW Drive Recorder support](doc/BMW.md) | BMW file naming, composites, hardware encoding, the probe experiment |
| [Live transcoding](doc/LiveTranscoding.md) | Composing BMW recordings while the car is still recording them |
| [Board stats](doc/BoardStats.md) | The board's own CPU, temperature, video encoder, disk (iostat) and memory figures, live and for the last week, on the web UI's Board tab |
| [Vehicle telemetry](doc/Telemetry.md) | Recording OBD-II data (speed, RPM, throttle, ...) from a Bluetooth dongle alongside the recordings, with an overlay and optional burn-in |
| [Installing on a Radxa Zero 3W](doc/RadxaZero3W.md) | Generic installer, pointing setup at this fork, building ffmpeg-rockchip |
| [Wi-Fi and the access point](doc/Networking.md) | Which network software each board runs (NetworkManager, netplan, networkd, dhcpcd, ...) and how Wi-Fi and the access point are set up on each |
| [Development](doc/Development.md) | Repo layout, tests, trying changes on the board |
| [Code review notes](doc/CodeReview.md) | Known issues and suggested fixes |
| [One-step setup](doc/OneStepSetup.md) | Flashing an image and the config file |
| [Archive to a CIFS/NFS share](doc/SetupShare.md) | Windows/Samba/NAS archive setup |
| [Archive with rsync](doc/SetupRSync.md) | rsync over SSH |
| [Archive with rclone](doc/SetupRClone.md) | Cloud storage (Google Drive, S3, ...) |
| [Notifications](doc/ConfigureNotificationsForArchive.md) | Push notifications when archiving starts/finishes |
| [External drive on a Pi 4](doc/Pi4ExternalDriveSetup.md) | Storing the drive images on a USB SSD |
| [Building an image](pi-gen-sources/Readme.md) | Building a flashable Raspberry Pi OS image |
| [Renamed from teslausb](doc/Rename.md) | What changed in the rename, and how existing boards move over |

Setup downloads from `gwmullin/bmwUSB` by default (`REPO`, `REPO_NAME` and
`BRANCH` in `dashcam-usb_setup_variables.conf` choose another source). On the
Radxa Zero 3W, see [RadxaZero3W.md](doc/RadxaZero3W.md).

## Intro

Raspberry Pi and other [SBCs](## "Single Board Computers") can emulate a USB drive, so can act as a drive for your car to write dashcam footage to. Because the SBC has full access to the emulated drive, it can:

- automatically copy the recordings to an archive server when you get home
- combine a multi-camera recording into one video as it's recorded
- automatically repair filesystem corruption caused by the car cutting power without unmounting the drive
- serve up a web UI to view or download the recordings
- keep more recordings than the car would (assuming large enough storage)

Upstream teslausb's [wiki](https://github.com/marcone/teslausb/wiki) has more
background on how the drive emulation and archiving work.

## Prerequisites

### Assumptions

- You park in range of your wireless network.
- Your wireless network is configured with WPA2 PSK access.

### Hardware

Required:

- [A Raspberry Pi or other SBC that supports USB OTG](https://github.com/marcone/teslausb/wiki/Hardware).
- A Micro SD card, at least 64 GB in size, and an adapter (if necessary) to connect the card to your computer.
- Cable(s) to connect the SBC to the car (USB A/Micro B cable for the Pi Zero, USB A/C cable for the Pi 4 and 5, other SBCs vary)

Optional:

- A case and/or cooler for the SBC. For the Raspberry Pi 4 I like the ["armor case"](https://www.amazon.com/s?k=Raspberry+Pi+4+Armor+Case) (available with or without fans), which appears to do a good job of protecting the Pi while keeping it cool.
- USB Splitter if you don't want to lose a front USB port. [The Onvian Splitter](https://www.amazon.com/gp/product/B01KX4TKH6) has been reported working by multiple people on reddit. Some SBCs require separate power and data connection, so may require a splitter or a USB hub to connect to the car.

## Installing

On a Raspberry Pi, use upstream teslausb's [prebuilt image](https://github.com/marcone/teslausb/releases) with the [one step setup instructions](doc/OneStepSetup.md), and set `REPO=gwmullin` and `REPO_NAME=bmwUSB` in the config file so setup installs Dashcam USB. On the Radxa Zero 3W and other SBCs, see [RadxaZero3W.md](doc/RadxaZero3W.md) and upstream's [installation notes](https://github.com/marcone/teslausb/wiki/Installation).

## Contributing

You're welcome to contribute to this repo by submitting pull requests and creating issues.
For pull requests, please split complex changes into multiple pull requests when feasible, and follow the existing code style.

## Meta

teslausb, which this project grew from, contains steps and scripts originally from [this thread on Reddit](https://www.reddit.com/r/teslamotors/comments/9m9gyk/build_a_smart_usb_drive_for_your_tesla_dash_cam/)

Many people in that thread suggested that the scripts be hosted on GitHub but the author didn't seem interested in making that happen, so GitHub user "cimryan" hosted the scripts on GitHub with the Reddit user's permission.
