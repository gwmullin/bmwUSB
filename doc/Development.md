# Developing Dashcam USB

## Repository layout

| Path | Contents |
|---|---|
| [run/](../run/) | Runtime scripts installed to `/root/bin`: `archiveloop`, snapshot handling, gadget control, notifications, `bmwcam.py`, `bmw_probe.py` |
| [run/*_archive/](../run/) | One directory per archive backend (see [Architecture.md](Architecture.md#archive-modules)) |
| [setup/pi/](../setup/pi/) | `setup-dashcam-usb` and the configure/create scripts it runs |
| [setup/generic/](../setup/generic/) | Pre-installer for non-Raspberry Pi boards |
| [pi-gen-sources/](../pi-gen-sources/) | Raspberry Pi image build: `rc.local`, config sample |
| [www/](../www/) | Web UI (static HTML/JS, shell CGI, nginx config, FUSE helper) |
| [tools/](../tools/) | Standalone helpers: `install-ffmpeg-rockchip.sh`, `bmw_fake_recorder.py`, image resize, snapshot link checks |
| [tests/](../tests/) | `test_bmwcam.py`, `test_bmwlive.py` (Python unit tests), shell tests for backing-file creation |
| [sample-footage/](../sample-footage/) | Local-only real footage and probe sessions (git-ignored) |
| [doc/](.) | Documentation |

Upstream teslausb also has a [wiki](https://github.com/marcone/teslausb/wiki)
covering hardware and general setup.

## Tests and checks

Python (standard library only, no pytest needed):

```bash
python3 tests/test_bmwcam.py
```

```bash
python3 tests/test_bmwlive.py
```

```bash
python3 tests/test_bmwobd.py
```

```bash
python3 tests/test_boardstats.py
```

```bash
node --test tests/test_webui_api.mjs tests/test_webui_clips.mjs tests/test_webui_telemetry.mjs tests/test_webui_boardstats.mjs
```

The compose and MP4 tests run only when `ffmpeg` with `libx265` is on PATH;
otherwise they're skipped.

Shell scripts are checked with ShellCheck in CI
([.github/workflows/shellcheck.yml](../.github/workflows/shellcheck.yml)):

```bash
./check.sh
```

`check.sh` covers a fixed list of scripts. `run/make_snapshot.sh` and the
archive modules aren't in it, so run `shellcheck` on those by hand if you
change them. CI doesn't run the Python tests.

## Working without the car

* `bmwcam.py scan|inspect|compose` work on any directory of BMW-named files,
  e.g. `sample-footage/raw/`.
* `tools/bmw_fake_recorder.py` writes synthetic BMW clips progressively, with
  a choice of write patterns, and `bmw_probe.py run --dir` can watch it. See
  [BMW.md](BMW.md#testing-without-the-car).
* `bmwcam.py compose -n` prints the ffmpeg commands without running them.

## Trying changes on the device

Setup copies scripts from GitHub, so for quick iteration copy files straight
to the board instead:

```bash
ssh root@<board> /root/bin/remountfs_rw
```

```bash
scp run/bmwcam.py run/archiveloop root@<board>:/root/bin/
```

Then reboot the board (archiveloop only re-reads scripts and config when it
starts). Keep the executable bit: `setup-dashcam-usb` sets it when installing,
but `scp` copies the local mode. To install a branch properly, set `BRANCH`
(and `REPO`/`REPO_NAME`) in the config and run `/root/bin/setup-dashcam-usb`.

## Conventions

* Shell scripts use `#!/bin/bash -eu`; follow the existing style and keep
  ShellCheck clean.
* Python tools use only the standard library, so nothing has to be
  pip-installed on the read-only root filesystem.
* `archive-clips.sh` takes `ROOT LIST` pairs and must delete each source
  file after it's uploaded; archiveloop works out what was archived from
  which links disappeared.
* Anything that reads the car's drive must go through a snapshot or reflink,
  never the live `cam_disk.bin`.
