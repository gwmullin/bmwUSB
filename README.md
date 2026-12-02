# bmwUSB

bmwUSB is a fork of [teslausb](https://github.com/marcone/teslausb) that adds
support for the **BMW Drive Recorder**, targeting the Radxa Zero 3W (RK3566).
It keeps all of teslausb's Tesla features, and additionally:

- archives BMW Drive Recorder clips (`<date>_<time>_<type>_Camera_<position>.mp4`)
  grouped by event type and date
- combines the cameras of each BMW recording into a single H.265 video
  (2x2 grid or side by side), using the RK3566's hardware encoder
- includes a probe for recording how the car writes its files, aimed at
  near-realtime re-encoding

## Documentation

| Document | What it covers |
|---|---|
| [How bmwUSB works](doc/Architecture.md) | Architecture, storage layout, the archive loop, and a reference of every component and the program that runs it |
| [BMW Drive Recorder support](doc/BMW.md) | BMW file naming, composites, hardware encoding, the probe experiment |
| [Live transcoding](doc/LiveTranscoding.md) | Composing BMW recordings while the car is still recording them |
| [Installing on a Radxa Zero 3W](doc/RadxaZero3W.md) | Generic installer, pointing setup at this fork, building ffmpeg-rockchip |
| [Development](doc/Development.md) | Repo layout, tests, trying changes on the board |
| [Code review notes](doc/CodeReview.md) | Known issues and suggested fixes |
| [One-step setup](doc/OneStepSetup.md) | Flashing an image and the config file |
| [Archive to a CIFS/NFS share](doc/SetupShare.md) | Windows/Samba/NAS archive setup |
| [Archive with rsync](doc/SetupRSync.md) | rsync over SSH |
| [Archive with rclone](doc/SetupRClone.md) | Cloud storage (Google Drive, S3, ...) |
| [Notifications](doc/ConfigureNotificationsForArchive.md) | Push notifications when archiving starts/finishes |
| [External drive on a Pi 4](doc/Pi4ExternalDriveSetup.md) | Storing the drive images on a USB SSD |
| [Building an image](pi-gen-sources/Readme.md) | Building a flashable Raspberry Pi OS image |

To install from this fork rather than upstream teslausb, set `REPO=gwmullin`,
`REPO_NAME=bmwUSB` and `BRANCH` in `teslausb_setup_variables.conf`.
On the Radxa Zero 3W, see [RadxaZero3W.md](doc/RadxaZero3W.md): the generic
installer needs an extra step to use this fork.

## Intro (from teslausb)

Raspberry Pi and other [SBCs](## "Single Board Computers") can emulate a USB drive, so can act as a drive for your Tesla to write dashcam footage to. Because the SBC has full access to the emulated drive, it can:

- automatically copy the recordings to an archive server when you get home
- hold both dashcam recordings and music files
- automatically repair filesystem corruption produced by the Tesla's current failure to properly dismount the USB drives before cutting power to the USB ports
- serve up a web UI to view or download the recordings
- retain more than one hour of RecentClips (assuming large enough storage)

This video (not mine) has a nice overview of teslausb and how to install it:

[![teslausb intro and installation](http://img.youtube.com/vi/ETs6r1vKTO8/0.jpg)](http://www.youtube.com/watch?v=ETs6r1vKTO8 "teslausb intro and installation")

If you are interested in having more detailed information about how TeslaUsb works, have a look into the [wiki](https://github.com/marcone/teslausb/wiki).

## Prerequisites

### Assumptions

- You park in range of your wireless network.
- Your wireless network is configured with WPA2 PSK access.

### Hardware

Required:

- [A Raspberry Pi or other SBC that supports USB OTG](https://github.com/marcone/teslausb/wiki/Hardware).
- A Micro SD card, at least 64 GB in size, and an adapter (if necessary) to connect the card to your computer.
- Cable(s) to connect the SBC to the Tesla (USB A/Micro B cable for the Pi Zero, USB A/C cable for the Pi 4 and 5, other SBCs vary)

Optional:

- A case and/or cooler for the SBC. For the Raspberry Pi 4 I like the ["armor case"](https://www.amazon.com/s?k=Raspberry+Pi+4+Armor+Case) (available with or without fans), which appears to do a good job of protecting the Pi while keeping it cool.
- USB Splitter if you don't want to lose a front USB port. [The Onvian Splitter](https://www.amazon.com/gp/product/B01KX4TKH6) has been reported working by multiple people on reddit. Some SBCs require separate power and data connection, so may require a splitter or a USB hub to connect to the car.

## Installing

To install teslausb on a Raspberry Pi, it is recommended to use the [prebuilt image](https://github.com/marcone/teslausb/releases) and [one step setup instructions](doc/OneStepSetup.md). For other SBCs, start [here](https://github.com/marcone/teslausb/wiki/Installation)

## Contributing

You're welcome to contribute to this repo by submitting pull requests and creating issues.
For pull requests, please split complex changes into multiple pull requests when feasible, and follow the existing code style.

## Meta

This repo contains steps and scripts originally from [this thread on Reddit](https://www.reddit.com/r/teslamotors/comments/9m9gyk/build_a_smart_usb_drive_for_your_tesla_dash_cam/)

Many people in that thread suggested that the scripts be hosted on GitHub but the author didn't seem interested in making that happen, so GitHub user "cimryan" hosted the scripts on GitHub with the Reddit user's permission.
