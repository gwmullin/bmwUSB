#!/usr/bin/env python3
"""dashcam_settings - read and change Dashcam USB's settings from the web UI.

The settings are the exported variables in /root/dashcam-usb_setup_variables.conf
(see pi-gen-sources/00-dashcam-usb-tweaks/files/dashcam-usb_setup_variables.conf.sample).
That file lives on the root filesystem, which is mounted read-only once setup
is done. To change it this script:

  1. takes a lock, so two saves can't interleave,
  2. remounts / read-write if it's read-only,
  3. writes the new file next to the old one, checks that bash can source it
     (as setup's safesource does), fsyncs it and renames it over the old one,
  4. keeps the previous version in /mutable/settings-backups/ (last 20),
  5. syncs and remounts / read-only again (only if it was read-only before).

Edits keep the file's comments and layout: an existing "export KEY=" line is
changed in place, a commented-out sample line ("#export KEY=...") gets the
active line right below it, and anything else is added at the end. Clearing
a setting comments its line out.

Most settings are read by archiveloop when it starts, so restarting the
dashcam-usb service applies them. Others (network, sharing, archive server
credentials, drive sizes, ...) are applied by setup, and a few (exFAT, root
size) only when something is first created. Every option carries an "apply"
tag saying which, and the web UI offers the matching action.

Saved Wi-Fi networks are kept wherever the board's network software keeps
them (netcaps.py works out which): NetworkManager profiles, netplan (a file
of their own, /etc/netplan/60-dashcam-usb-wifi.yaml), a wpa_supplicant config
or iwd's network files. Bluetooth devices are managed through bluetoothctl.

Usage (as root; cgi-bin/settings.sh runs it through sudo):
    dashcam_settings.py web ACTION        JSON in on stdin, JSON out on stdout
    dashcam_settings.py get KEY           print one setting's value
    dashcam_settings.py set KEY=VALUE...  change settings from the command line

ACTION is one of get, set, wifi-scan, wifi-saved, wifi-add, wifi-remove,
network, bt-scan, bt-pair, bt-remove, apply, setup-log, version, update-check.

Environment (for development and tests):
    DASHCAM_SETTINGS_FILE      config file to use
    DASHCAM_SETTINGS_BACKUPS   backup directory ("" = no backups)
    DASHCAM_SETTINGS_NO_REMOUNT=1   never remount anything
"""

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import time

HERE = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, HERE)
try:
    import netcaps   # installed next to this script by setup
except ImportError:
    netcaps = None

CONFIG_FILE = "/root/dashcam-usb_setup_variables.conf"
OLD_CONFIG_FILE = "/root/teslausb_setup_variables.conf"
BACKUP_DIR = "/mutable/settings-backups"
BACKUPS_KEPT = 20
LOCK_FILE = "/run/dashcam-settings.lock"
SERVICE = "dashcam-usb.service"
SETUP_SCRIPT = "/root/bin/setup-dashcam-usb"
SETUP_UNIT = "dashcam-usb-websetup"
RESTART_UNIT = "dashcam-usb-webrestart"
BOOT_DIR = "/dashcam-usb"
UI_MARKER = "# Set from the web UI"
VERSION_FILE = "/root/dashcam-usb.version"   # written by setup when it finishes
GITHUB_API = "https://api.github.com"

# ---------------------------------------------------------------------------
# The options
# ---------------------------------------------------------------------------
# apply:
#   restart  read by archiveloop when it starts: restart the service
#   setup    applied by setup (re-run setup, then reboot)
#   initial  only used when the drives / partitions are first created
#   now      applied as soon as it's saved (e.g. Wi-Fi networks)
# type: string, secret, bool, int, enum, size, array, text
#
# Each field may have: default (what's used when the setting isn't in the
# file), options (enum: [value, label]), placeholder, help, min/max (int),
# discover ("wifi" or "bluetooth"), show_if ({KEY: [values]}), danger (the UI
# asks before saving a change, unless the new value is in safe_values),
# advanced (hidden until "Show advanced" is ticked), pattern/minlength.


def F(key, label, type="string", apply="restart", **kw):
    d = {"key": key, "label": label, "type": type, "apply": apply}
    d.update(kw)
    return d


def onoff(key, label, default, apply="restart", **kw):
    return F(key, label, "bool", apply, default="true" if default else "false", **kw)


def notifier(name, prefix, fields, help=None, apply="restart"):
    """A notification service's section: its _ENABLED switch (apply="setup"
    for services whose packages setup installs) and its fields, shown while
    it's on."""
    enabled = prefix + "_ENABLED"
    out = [onoff(enabled, f"Send {name} notifications", False, apply=apply)]
    for f in fields:
        f.setdefault("show_if", {enabled: ["true"]})
        out.append(f)
    sec = {"id": prefix.lower(), "title": name, "fields": out}
    if help:
        sec["help"] = help
    return sec


ARCHIVE_IS = lambda *systems: {"ARCHIVE_SYSTEM": list(systems)}  # noqa: E731

GROUPS = [
    {
        "id": "network", "title": "Network",
        "help": "Wi-Fi the board joins to archive, its own access point, and its name on the network.",
        "sections": [
            {"id": "netcaps", "title": "This board's network",
             "help": "What the board runs its network with and what its Wi-Fi chip can do. Setup uses "
                     "the same findings to decide how to build the access point.",
             "fields": [], "widget": "network-caps"},
            {"id": "wifi", "title": "Wi-Fi",
             "help": "The network used for archiving. Saving a network here adds it to the board's "
                     "saved networks right away; it connects whenever the network is in range.",
             "fields": [
                 F("SSID", "Network name (SSID)", apply="now", discover="wifi",
                   placeholder="your_ssid"),
                 F("WIFIPASS", "Password", "secret", apply="now"),
             ],
             "widget": "wifi-saved"},
            {"id": "ap", "title": "Access point",
             "help": "Make the board a Wi-Fi access point too, so you can reach it on the road.",
             "fields": [
                 F("AP_SSID", "Access point name", apply="setup", placeholder="DASHCAM USB WIFI"),
                 F("AP_PASS", "Access point password", "secret", apply="setup", minlength=8,
                   help="At least 8 characters; 'password' isn't accepted."),
                 F("AP_IP", "Access point IP address", apply="setup", placeholder="192.168.66.1",
                   pattern=r"^(\d{1,3}\.){3}\d{1,3}$",
                   help="Clients get x.x.x.10-254, so keep the AP's address out of that range."),
             ], "widget": "ap-status"},
            {"id": "identity", "title": "Name and time",
             "fields": [
                 F("DASHCAM_USB_HOSTNAME", "Hostname", apply="setup", placeholder="dashcam-usb",
                   pattern=r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"),
                 F("TIME_ZONE", "Time zone", apply="setup", placeholder="America/Los_Angeles",
                   help="A tz database name, or 'auto' to detect it.", suggest="timezones"),
             ]},
        ],
    },
    {
        "id": "archive", "title": "Archiving",
        "help": "Where recordings are copied when the board is home, and which ones.",
        "sections": [
            {"id": "method", "title": "Archive method", "fields": [
                F("ARCHIVE_SYSTEM", "Archive to", "enum", apply="setup", default="none", options=[
                    ["none", "Nothing (keep recordings on the board)"],
                    ["cifs", "Windows / Mac / NAS share (CIFS)"],
                    ["rsync", "rsync over SSH"],
                    ["rclone", "rclone (cloud storage)"],
                    ["nfs", "NFS share"],
                ]),
                F("ARCHIVE_DELAY", "Delay before archiving (seconds)", "int", default="20", min=0,
                  help="Time between connecting to Wi-Fi and starting to archive."),
            ]},
            {"id": "cifs", "title": "CIFS share", "show_if": ARCHIVE_IS("cifs"), "fields": [
                F("ARCHIVE_SERVER", "Server name or IP", apply="setup"),
                F("SHARE_NAME", "Share (and optional path)", apply="setup",
                  placeholder="your_archive_share/optional_path"),
                F("SHARE_USER", "User name", apply="setup"),
                F("SHARE_PASSWORD", "Password", "secret", apply="setup"),
                F("SHARE_DOMAIN", "Domain", apply="setup", advanced=True),
                F("CIFS_VERSION", "CIFS version", apply="setup", placeholder="3.0", advanced=True),
                F("CIFS_SEC", "CIFS security", apply="setup", placeholder="ntlm", advanced=True),
                F("MUSIC_SHARE_NAME", "Music share (copied to the music drive)", apply="setup",
                  placeholder="your_music_share/music_folder"),
            ]},
            {"id": "rsync", "title": "rsync", "show_if": ARCHIVE_IS("rsync"),
             "help": "Uses SSH public key authentication (see doc/SetupRSync.md).", "fields": [
                 F("RSYNC_USER", "User name", apply="setup"),
                 F("RSYNC_SERVER", "Server name or IP", apply="setup"),
                 F("RSYNC_PATH", "Path on the server", apply="setup"),
             ]},
            {"id": "rclone", "title": "rclone", "show_if": ARCHIVE_IS("rclone"),
             "help": "The rclone remote has to be configured on the board (see doc/SetupRClone.md).",
             "fields": [
                 F("RCLONE_DRIVE", "Remote name", apply="setup"),
                 F("RCLONE_PATH", "Path on the remote", apply="setup"),
                 F("ARCHIVE_SERVER", "Server to check for reachability", apply="setup",
                   placeholder="8.8.8.8"),
                 F("RCLONE_FLAGS", "Extra rclone flags", "array", apply="restart",
                   help="One flag per line."),
             ]},
            {"id": "nfs", "title": "NFS share", "show_if": ARCHIVE_IS("nfs"), "fields": [
                F("ARCHIVE_SERVER", "Server name or IP", apply="setup"),
                F("SHARE_NAME", "Export path", apply="setup", placeholder="/volume1/TeslaCam"),
            ]},
            {"id": "what", "title": "What to archive", "fields": [
                onoff("ARCHIVE_BMWCLIPS", "BMW Drive Recorder clips", True),
                onoff("ARCHIVE_SAVEDCLIPS", "Saved clips", True),
                onoff("ARCHIVE_SENTRYCLIPS", "Sentry clips", True),
                onoff("ARCHIVE_TRACKMODECLIPS", "Track mode clips", True),
                onoff("ARCHIVE_RECENTCLIPS", "Recent clips", False),
            ]},
            {"id": "triggers", "title": "Trigger files", "advanced": True,
             "help": "Create a file in the archive after a clip type is uploaded (e.g. for tesla_dashcam).",
             "fields": [
                 F("TRIGGER_FILE_SAVED", "After saved clips", placeholder="ARCHIVE_UPLOADED"),
                 F("TRIGGER_FILE_SENTRY", "After sentry clips", placeholder="ARCHIVE_UPLOADED"),
                 F("TRIGGER_FILE_RECENT", "After recent clips", placeholder="ARCHIVE_UPLOADED"),
                 F("TRIGGER_FILE_ANY", "After any clips", placeholder="ARCHIVE_UPLOADED"),
             ]},
        ],
    },
    {
        "id": "bmw", "title": "BMW recordings",
        "help": "Combining the BMW Drive Recorder's cameras into one video (see doc/BMW.md).",
        "sections": [
            {"id": "compose", "title": "Composites", "fields": [
                onoff("BMW_COMPOSE", "Combine cameras into one video", True),
                onoff("BMW_ARCHIVE_RAW", "Also upload the raw camera clips", True),
                onoff("BMW_DELETE_RAW", "Delete raw clips once their composite is done", False,
                      danger=True, safe_values=["false"], help="The composites on the board are then the only copy."),
                onoff("BMW_COMPOSE_ALLOW_SOFTWARE", "Allow software encoding (slow)", False),
                F("BMW_COMPOSE_LAYOUT", "Camera layout", placeholder="Front,Rear;Left,Right",
                  help="2x2 order, row by row."),
                F("BMW_COMPOSE_TILE", "Tile size per camera", placeholder="960x540",
                  pattern=r"^(\d+x\d+|native)$"),
                F("BMW_COMPOSE_BITRATE", "Hardware encoder bitrate", placeholder="8M",
                  pattern=r"^\d+[kKmM]?$"),
                F("BMW_COMPOSE_CRF", "Software encoder quality (CRF)", "int", placeholder="26",
                  min=0, max=51),
            ]},
            {"id": "compose-limits", "title": "Composing limits", "advanced": True, "fields": [
                F("BMW_COMPOSE_MAX_SECONDS", "Time budget per archive run (s, 0 = none)", "int",
                  placeholder="1800", min=0),
                F("BMW_COMPOSE_TIMEOUT", "Kill one ffmpeg run after (s)", "int", placeholder="600", min=1),
                F("BMW_COMPOSE_MAX_FAILURES", "Give up on a clip after N failures", "int",
                  placeholder="3", min=1),
                F("BMW_INCOMPLETE_RUNS", "Runs to wait for an unfinished clip", "int",
                  placeholder="2", min=0),
                F("BMW_COMPOSE_EXTRA_ARGS", "Extra ffmpeg output options"),
            ]},
            {"id": "live", "title": "Live composing",
             "help": "Build composites while the car is still recording (doc/LiveTranscoding.md).",
             "fields": [
                 onoff("BMW_LIVE", "Compose while driving", False),
                 F("BMW_LIVE_INTERVAL", "Seconds between drive snapshots", "int", placeholder="5",
                   min=1, show_if={"BMW_LIVE": ["true"]}),
                 F("BMW_LIVE_STALL_SECONDS", "A file that stops growing this long is finished (s)",
                   "int", placeholder="90", min=1, show_if={"BMW_LIVE": ["true"]}),
                 F("BMW_LIVE_MAX_TEMP", "Pause above this CPU temperature (°C)", "int",
                   placeholder="80", min=40, max=110, show_if={"BMW_LIVE": ["true"]}),
                 F("BMW_LIVE_WAIT", "Archive waits this long for a live composite (s)", "int",
                   placeholder="300", min=0, show_if={"BMW_LIVE": ["true"]}),
             ]},
            {"id": "probe", "title": "Write probe (experimental)", "advanced": True, "fields": [
                onoff("BMW_PROBE", "Record how the car writes to the drive", False),
                F("BMW_PROBE_INTERVAL", "Seconds between snapshots", "int", placeholder="5", min=1),
                F("BMW_PROBE_SAVE_PARTIALS_MB", "Keep copies of in-progress files (MB)", "int",
                  placeholder="2000", min=0),
            ]},
        ],
    },
    {
        "id": "telemetry", "title": "Vehicle telemetry",
        "help": "OBD-II data from a Bluetooth ELM327 dongle (doc/Telemetry.md), charted on the "
                "OBD tab and kept with each recording.",
        "sections": [
            {"id": "obd-collect", "title": "Data collection",
             "help": "The dongle, which values are recorded and which are burned into the video. "
                     "Saved on its own (in bmw_obd.json, not the settings file) and picked up by "
                     "the logger within seconds.",
             "fields": [], "widget": "obd-collection"},
            {"id": "obd", "title": "Logger and Bluetooth", "fields": [
                onoff("BMW_OBD", "Record OBD-II telemetry", True, apply="setup",
                      help="Turning it on installs Bluetooth support when setup runs."),
                F("BMW_OBD_DEVICE", "Default dongle", discover="bluetooth",
                  placeholder="bt:00:1D:A5:00:00:00",
                  pattern=r"^((bt|ble):([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}|tcp:\S+:\d+|/dev/\S+)$",
                  help="Used until a dongle is chosen under Data collection above."),
                F("BMW_OBD_BLE_PASSKEY", "Bluetooth LE passkey", placeholder="123456",
                  pattern=r"^\d{1,6}$",
                  help="Given to a BLE dongle that asks to pair (the OBDLink CX uses 123456)."),
                F("BMW_OBD_KEEP_DAYS", "Delete raw logs older than (days)", "int", placeholder="30", min=1),
                F("BMW_OBD_MAX_MB", "Keep raw logs under (MB)", "int", placeholder="500", min=1),
                F("BMW_OBD_BRAKE_DECEL", "Braking threshold (km/h per second)", "int",
                  placeholder="5", min=1),
            ], "widget": "bluetooth"},
        ],
    },
    {
        "id": "storage", "title": "Drives & snapshots",
        "help": "The drives the car sees, and how the board keeps snapshots of them.",
        "sections": [
            {"id": "drives", "title": "Drive sizes",
             "help": "Setup creates each drive at this size. When setup runs again, a drive "
                     "whose size has changed is created again, empty, and a drive whose size "
                     "is cleared is deleted. Sizes are whole numbers with K, M or G.",
             "fields": [
                 F("CAM_SIZE", "Camera drive", "size", apply="setup", placeholder="40G", danger=True,
                   help="Changing it erases the camera drive (and its snapshots) at the next setup "
                        "run; clearing it removes the drive."),
                 F("MUSIC_SIZE", "Music drive (empty = none)", "size", apply="setup", danger=True,
                   placeholder="4G", help="Changing or clearing it erases the music drive at the "
                                          "next setup run."),
                 F("LIGHTSHOW_SIZE", "Light show drive (empty = none)", "size", apply="setup",
                   danger=True, placeholder="1G",
                   help="Changing or clearing it erases the light show drive at the next setup run."),
                 F("BOOMBOX_SIZE", "Boombox drive (empty = none)", "size", apply="setup",
                   danger=True, placeholder="100M",
                   help="Changing or clearing it erases the boombox drive at the next setup run."),
                 onoff("USE_EXFAT", "Format drives as exFAT", False, apply="initial",
                       help="Used when a drive is created; existing drives keep their format."),
                 F("DATA_DRIVE", "Separate data drive", apply="setup", placeholder="/dev/sda",
                   danger=True, pattern=r"^/dev/\S+$",
                   help="Setup wipes and repartitions this drive unless it already holds the "
                        "board's data partitions."),
                 F("INCREASE_ROOT_SIZE", "Grow the root filesystem by", "size", apply="initial",
                   help="Only possible before the backing store partition exists."),
             ]},
            {"id": "snapshots", "title": "Snapshots", "fields": [
                F("SNAPSHOT_INTERVAL", "Snapshot interval (seconds)", "int", placeholder="3480", min=60),
                F("SNAPSHOT_MODE", "Snapshot mode", "enum", default="hourly", options=[
                    ["hourly", "Regular snapshots"],
                    ["archive", "Only around archive runs (BMW)"],
                ], help="'Only around archive runs' isn't for Teslas: RecentClips is only kept by snapshots."),
                onoff("SNAPSHOTS_ENABLED", "Snapshots enabled", True, apply="setup", advanced=True,
                      danger=True, safe_values=["true"], help="Turning snapshots off makes setup download the scripts "
                                        "from a 'no-snapshots' branch, which this repository "
                                        "doesn't have, so setup would fail."),
            ]},
        ],
    },
    {
        "id": "notifications", "title": "Notifications",
        "help": "Messages sent when archiving starts and finishes.",
        "sections": [
            {"id": "general", "title": "General", "fields": [
                F("NOTIFICATION_TITLE", "Notification title", placeholder="(the hostname)"),
            ]},
            notifier("Pushover", "PUSHOVER", [
                F("PUSHOVER_USER_KEY", "User key", "secret"),
                F("PUSHOVER_APP_KEY", "App key", "secret")]),
            notifier("Gotify", "GOTIFY", [
                F("GOTIFY_DOMAIN", "Server URL", placeholder="https://gotify.domain.com"),
                F("GOTIFY_APP_TOKEN", "App token", "secret"),
                F("GOTIFY_PRIORITY", "Priority", "int", placeholder="5")]),
            notifier("ntfy", "NTFY", [
                F("NTFY_URL", "Topic URL", placeholder="https://ntfy.sh/yourtopic"),
                F("NTFY_TOKEN", "Access token", "secret"),
                F("NTFY_PRIORITY", "Priority", "int", placeholder="3", min=1, max=5)]),
            notifier("Telegram", "TELEGRAM", [
                F("TELEGRAM_CHAT_ID", "Chat ID"),
                F("TELEGRAM_BOT_TOKEN", "Bot token", "secret"),
                onoff("TELEGRAM_SILENT_NOTIFY", "Silent notifications", False)]),
            notifier("Discord", "DISCORD", [F("DISCORD_WEBHOOK_URL", "Webhook URL", "secret")]),
            notifier("Slack", "SLACK", [F("SLACK_WEBHOOK_URL", "Webhook URL", "secret")]),
            notifier("Signal", "SIGNAL", [
                F("SIGNAL_URL", "signal-cli REST URL", placeholder="http://host:8080"),
                F("SIGNAL_FROM_NUM", "From number"),
                F("SIGNAL_TO_NUM", "To number")]),
            notifier("Matrix", "MATRIX", apply="setup", fields=[
                F("MATRIX_SERVER_URL", "Server URL", placeholder="https://matrix.org"),
                F("MATRIX_USERNAME", "User name"),
                F("MATRIX_PASSWORD", "Password", "secret"),
                F("MATRIX_ROOM", "Room ID")]),
            notifier("IFTTT", "IFTTT", [
                F("IFTTT_EVENT_NAME", "Event name"),
                F("IFTTT_KEY", "Key", "secret")]),
            notifier("AWS SNS", "SNS", apply="setup", fields=[
                F("AWS_REGION", "Region", apply="setup", placeholder="us-east-1"),
                F("AWS_ACCESS_KEY_ID", "Access key ID"),
                F("AWS_SECRET_ACCESS_KEY", "Secret access key", "secret"),
                F("AWS_SNS_TOPIC_ARN", "Topic ARN")]),
            notifier("Webhook", "WEBHOOK", [F("WEBHOOK_URL", "URL")]),
            notifier("Shell command", "NOTIFICATION_COMMAND", [
                F("NOTIFICATION_COMMAND_START", "Command when archiving starts"),
                F("NOTIFICATION_COMMAND_FINISH", "Command when archiving finishes")]),
        ],
    },
    {
        "id": "keepawake", "title": "Keep car awake (Tesla)",
        "help": "Tesla only: keep the car's USB ports powered while archiving. Use only one method.",
        "sections": [
            {"id": "case", "title": "Sentry mode", "fields": [
                F("SENTRY_CASE", "How Sentry Mode is used", "enum", default="", options=[
                    ["", "Not set"],
                    ["1", "1: Sentry on everywhere except home; turned off after archiving"],
                    ["2", "2: Sentry off; turned on only while archiving"],
                    ["3", "3: No Sentry; periodic wake-up commands"],
                ]),
            ]},
            {"id": "teslafi", "title": "TeslaFi", "fields": [
                F("TESLAFI_API_TOKEN", "API token", "secret")]},
            {"id": "tessie", "title": "Tessie", "fields": [
                F("TESSIE_API_TOKEN", "API token", "secret"),
                F("TESSIE_VIN", "VIN", pattern=r"^[A-HJ-NPR-Z0-9]{17}$")]},
            {"id": "ble", "title": "Bluetooth LE", "fields": [
                F("TESLA_BLE_VIN", "VIN", apply="setup", pattern=r"^[A-HJ-NPR-Z0-9]{17}$",
                  help="Pair the key from the System tab afterwards.")]},
            {"id": "webhook", "title": "Webhook", "fields": [
                F("KEEP_AWAKE_WEBHOOK_URL", "Webhook URL")]},
        ],
    },
    {
        "id": "access", "title": "Access & security",
        "sections": [
            {"id": "web", "title": "Web interface",
             "help": "Without a password anyone on the board's networks can use this interface.",
             "fields": [
                 F("WEB_USERNAME", "User name", apply="setup"),
                 F("WEB_PASSWORD", "Password", "secret", apply="setup"),
             ]},
            {"id": "ssh", "title": "SSH", "fields": [
                F("SSH_ROOT_PUBLIC_KEY", "Root public key", "text", apply="setup",
                  placeholder="ssh-ed25519 AAAA... user@host"),
                onoff("SSH_DISABLE_PASSWORD_AUTHENTICATION", "Disable password logins", False,
                      apply="setup"),
            ]},
            {"id": "samba", "title": "Samba share (deprecated)", "fields": [
                onoff("SAMBA_ENABLED", "Share recordings over Samba", False, apply="setup"),
                onoff("SAMBA_GUEST", "Allow guest access", False, apply="setup",
                      show_if={"SAMBA_ENABLED": ["true"]}),
            ]},
        ],
    },
    {
        "id": "system", "title": "System",
        "sections": [
            {"id": "temperature", "title": "Temperature monitor",
             "help": "Temperatures are in milli-degrees C (68000 = 68 °C).", "fields": [
                 F("TEMPERATURE_WARNING", "Warning threshold", "int", placeholder="68000", min=0),
                 F("TEMPERATURE_CAUTION", "Caution threshold", "int", placeholder="55000", min=0),
                 F("TEMPERATURE_INTERVAL", "Log every (minutes)", "int", placeholder="60", min=1),
                 onoff("TEMPERATURE_POSTARCHIVE", "Log temperature after archiving", False),
             ]},
            {"id": "boardstats", "title": "Board stats",
             "help": "CPU, temperatures, video encoder, disk and memory use, recorded for the "
                     "Board tab (doc/BoardStats.md).", "fields": [
                 onoff("BOARD_STATS", "Record board stats", True),
                 F("BOARD_STATS_INTERVAL", "Record every (seconds)", "int", placeholder="5", min=1,
                   max=3600, show_if={"BOARD_STATS": ["true"]}),
                 F("BOARD_STATS_LIVE_INTERVAL", "Live view: sample every (seconds)", "int", placeholder="1",
                   min=1, max=3600, show_if={"BOARD_STATS": ["true"]}),
                 F("BOARD_STATS_KEEP_DAYS", "Keep history for (days)", "int", placeholder="7", min=1,
                   show_if={"BOARD_STATS": ["true"]}),
                 F("BOARD_STATS_MAX_MB", "Keep history under (MB)", "int", placeholder="50", min=1,
                   show_if={"BOARD_STATS": ["true"]}),
             ]},
            {"id": "tuning", "title": "Performance tuning", "advanced": True, "fields": [
                F("DIRTY_BACKGROUND_BYTES", "vm.dirty_background_bytes", "int", placeholder="65536",
                  min=0),
                F("DIRTY_RATIO", "vm.dirty_ratio", "int", placeholder="80", min=0, max=100),
                F("CPU_GOVERNOR", "CPU governor", placeholder="conservative",
                  pattern=r"^[a-z]+$"),
            ]},
            {"id": "setup", "title": "Setup", "advanced": True, "fields": [
                onoff("CONFIGURE_ARCHIVING", "Configure archiving during setup", True, apply="setup"),
                onoff("UPGRADE_PACKAGES", "Upgrade packages during setup", False, apply="setup"),
                F("INSTALL_USER_REQUESTED_PACKAGES", "Extra packages to install", apply="setup",
                  placeholder="iftop mosh sysstat"),
                F("REPO", "GitHub user", apply="setup", placeholder="gwmullin"),
                F("REPO_NAME", "Repository", apply="setup", placeholder="bmwUSB"),
                F("BRANCH", "Branch", apply="setup", placeholder="main-dev"),
            ]},
        ],
    },
]

# Old names envsetup.sh still reads when the new one isn't set (new: [old, ...])
ALIASES = {
    "ARCHIVE_SERVER": ["archiveserver"], "CAM_SIZE": ["camsize"], "MUSIC_SIZE": ["musicsize"],
    "SHARE_NAME": ["sharename"], "MUSIC_SHARE_NAME": ["musicsharename"],
    "SHARE_USER": ["shareuser"], "SHARE_PASSWORD": ["sharepassword"], "TIME_ZONE": ["timezone"],
    "DATA_DRIVE": ["USB_DRIVE", "usb_drive"], "ARCHIVE_DELAY": ["archivedelay"],
    "TRIGGER_FILE_SAVED": ["trigger_file_saved"], "TRIGGER_FILE_SENTRY": ["trigger_file_sentry"],
    "TRIGGER_FILE_ANY": ["trigger_file_any"], "PUSHOVER_ENABLED": ["pushover_enabled"],
    "PUSHOVER_USER_KEY": ["pushover_user_key"], "PUSHOVER_APP_KEY": ["pushover_app_key"],
    "GOTIFY_ENABLED": ["gotify_enabled"], "GOTIFY_DOMAIN": ["gotify_domain"],
    "GOTIFY_APP_TOKEN": ["gotify_app_token"], "GOTIFY_PRIORITY": ["gotify_priority"],
    "IFTTT_ENABLED": ["ifttt_enabled"], "IFTTT_EVENT_NAME": ["ifttt_event_name"],
    "IFTTT_KEY": ["ifttt_key"], "SNS_ENABLED": ["sns_enabled"], "AWS_REGION": ["aws_region"],
    "AWS_ACCESS_KEY_ID": ["aws_access_key_id"], "AWS_SECRET_ACCESS_KEY": ["aws_secret_key"],
    "AWS_SNS_TOPIC_ARN": ["aws_sns_topic_arn"], "DASHCAM_USB_HOSTNAME": ["TESLAUSB_HOSTNAME"],
}
OLD_NAMES = {old for olds in ALIASES.values() for old in olds}

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# what setup's dehumanize understands: a whole number with an optional unit
SIZE_RE = re.compile(r"^\d+(K|M|G|KB|MB|GB)?$")
# names that would change how the scripts that source the file run
RESERVED_RE = re.compile(r"^(PATH|HOME|IFS|SHELL|ENV|BASH_ENV|CDPATH|PS4|PROMPT_COMMAND|SHELLOPTS|"
                         r"BASHOPTS|GLOBIGNORE|PYTHONPATH|PYTHONHOME|PYTHONSTARTUP|PERL5LIB|"
                         r"LD_\w+|BASH_\w+|LC_\w+|LANG|TZ|TMPDIR|USER|LOGNAME|SUDO_\w+|"
                         r"SETUP_VARIABLES_FILE|OLD_SETUP_VARIABLES_FILE|SOURCE_DIR|INSTALL_DIR|"
                         r"FLOCKED|STATUSLED|CMDLINE_PATH|PICONFIG_PATH)$")
# variables without their own control whose value is kept from the browser
SECRET_NAME_RE = re.compile(r"PASS|SECRET|TOKEN|PSK|KEY|CREDENTIAL", re.I)


def all_fields():
    """{key: field} over all groups (a key in two sections shares one field)."""
    out = {}
    for g in GROUPS:
        for s in g["sections"]:
            for f in s["fields"]:
                out.setdefault(f["key"], f)
    return out


FIELDS = all_fields()


# ---------------------------------------------------------------------------
# Reading and editing the file
# ---------------------------------------------------------------------------

# "export KEY=value", or a bare "KEY=value" (the file is sourced, so that
# sets the variable too)
ASSIGN_RE = re.compile(r"^(\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
COMMENTED_RE = re.compile(r"^\s*#+\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=")
# characters that end an unquoted shell word
WORD_END = set(" \t\n;&|<>()")
# the most lines one assignment is followed over (an unclosed quote)
MAX_SPAN = 200


class Incomplete(Exception):
    """A quote or array that isn't closed on the text given."""


def scan_word(s, i):
    """Read the shell word of s that starts at i, as bash would for the value
    of an assignment (no word splitting or globbing; quotes and backslashes
    removed). Returns (value, dynamic, end): dynamic is True when bash would
    expand something ($VAR, $(cmd), `cmd`, ~) that isn't evaluated here.
    Raises Incomplete if a quote is still open at the end of s."""
    out, dynamic, n = [], False, len(s)
    if i < n and s[i] == "~":
        dynamic = True
    while i < n:
        c = s[i]
        if c in WORD_END:
            break
        if c == "\\":
            if i + 1 >= n:
                raise Incomplete()        # a line continuation
            if s[i + 1] != "\n":
                out.append(s[i + 1])
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Incomplete()
            out.append(s[i + 1:j])
            i = j + 1
        elif c == '"':
            i += 1
            while True:
                if i >= n:
                    raise Incomplete()
                c = s[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n and s[i + 1] in '$`"\\\n':
                    if s[i + 1] != "\n":
                        out.append(s[i + 1])
                    i += 2
                    continue
                if c in "$`":
                    dynamic = True
                out.append(c)
                i += 1
        else:
            if c in "$`":
                dynamic = True
            out.append(c)
            i += 1
    return "".join(out), dynamic, i


def _parse_rhs(s):
    """(value, dynamic) of the text after "KEY=" (raises Incomplete)."""
    if s.startswith("("):
        items, dynamic, i, n = [], False, 1, len(s)
        while True:
            while i < n and s[i] in " \t\n":
                i += 1
            if i >= n:
                raise Incomplete()
            if s[i] == ")":
                break
            if s[i] == "#":               # a comment inside the array
                j = s.find("\n", i)
                if j < 0:
                    raise Incomplete()
                i = j
                continue
            value, dyn, end = scan_word(s, i)
            if end == i:                  # something we don't understand
                return s.strip(), True
            items.append(value)
            dynamic = dynamic or dyn
            i = end
        return (s.strip(), True) if dynamic else (items, False)
    value, dynamic, _ = scan_word(s, 0)
    if dynamic:
        return re.split(r"\s+#", s.strip(), maxsplit=1)[0].strip(), True
    return value, False


def parse_value(raw):
    """The value of the right-hand side of KEY=... as bash would see it.
    Returns (value, dynamic): dynamic is True when the value depends on
    expansions ($VAR, `cmd`) we don't evaluate, or is cut off (an unclosed
    quote); value is then the raw text. Arrays come back as lists."""
    try:
        return _parse_rhs(raw)
    except Incomplete:
        return raw.strip(), True


def assignments(lines):
    """[(key, start, end, indent, value, dynamic)] for each active assignment
    in lines; start..end are the lines it covers (more than one when a
    quoted value or an array goes on over several lines)."""
    out, i = [], 0
    while i < len(lines):
        m = ASSIGN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        rhs, end = m[3], i
        while True:
            try:
                value, dynamic = _parse_rhs(rhs)
                break
            except Incomplete:
                if end + 1 >= len(lines) or end - i >= MAX_SPAN:
                    value, dynamic, end = m[3].strip(), True, i
                    break
                end += 1
                rhs += "\n" + lines[end]
        out.append((m[2], i, end, m[1], value, dynamic))
        i = end + 1
    return out


def parse_config(text):
    """{KEY: {"value", "dynamic", "line"}} for every active assignment (the
    last one wins, as in bash)."""
    out = {}
    for key, start, _end, _indent, value, dynamic in assignments(text.splitlines()):
        out[key] = {"value": value, "dynamic": dynamic, "line": start}
    return out


def quote(value):
    """A bash word for value: single quotes, with ' written as '\\''."""
    if value == "":
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_./:@%+,=-]+", value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def render_assignment(key, value):
    if isinstance(value, list):
        return f"export {key}=(" + " ".join(quote(v) for v in value) + ")"
    return f"export {key}={quote(value)}"


def apply_changes(text, changes):
    """Return text with changes ({KEY: value, or None to clear}) applied,
    keeping everything else as it is."""
    lines = text.splitlines()
    trailing_newline = text.endswith("\n") or not text
    appended = []

    def comment_out(a):
        for i in range(a[1], a[2] + 1):
            lines[i] = "#" + lines[i].lstrip()

    for key, value in changes.items():
        names = [key] + ALIASES.get(key, [])
        active = [a for a in assignments(lines) if a[0] in names]
        if value is None:
            for a in active:
                comment_out(a)
            continue
        new = render_assignment(key, value)
        own = [a for a in active if a[0] == key]
        if own and len(active) == 1 and (own[0][4], own[0][5]) == (value, False):
            continue  # already set to that: keep the line as it's written
        if own:
            last = own[-1]
            # replace the last one (the one bash uses), from the bottom up
            # so the line numbers of the others stay right
            for a in sorted(active, key=lambda a: -a[1]):
                if a is last:
                    lines[a[1]:a[2] + 1] = [a[3] + new]
                else:
                    comment_out(a)
            continue
        # only an old name: comment it out and add the new name after it
        for a in active:
            comment_out(a)
        sample = [i for i, l in enumerate(lines) if (m := COMMENTED_RE.match(l)) and m[1] == key]
        if active:
            lines.insert(active[-1][2] + 1, new)
        elif sample:
            lines.insert(sample[-1] + 1, new)
        else:
            appended.append(new)
    if appended:
        if UI_MARKER not in lines:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(UI_MARKER)
        lines.extend(appended)
    out = "\n".join(lines)
    return out + "\n" if trailing_newline or appended else out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate(key, value):
    """Normalized value for key, or raises ValueError. None clears the setting."""
    if not KEY_RE.match(key):
        raise ValueError(f"{key}: not a valid variable name")
    if key not in FIELDS:
        if RESERVED_RE.match(key):
            raise ValueError(f"{key}: that name is used by the system and can't be set here")
        if key in OLD_NAMES:
            new = next(k for k, olds in ALIASES.items() if key in olds)
            raise ValueError(f"{key}: that's the old name of {new}; set {new} instead")
    if value is None:
        return None
    f = FIELDS.get(key) or {"type": "secret" if SECRET_NAME_RE.search(key) else "string",
                            "label": key}
    label = f["label"]
    t = f["type"]
    if t == "array":
        if isinstance(value, str):
            value = [v for v in value.splitlines() if v.strip()]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{label}: expected a list of strings")
        for v in value:
            if "\n" in v or "\0" in v:
                raise ValueError(f"{label}: no line breaks allowed")
        return [v.strip() for v in value]
    if isinstance(value, bool):
        value = "true" if value else "false"
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"{label}: expected text")
    if "\0" in value or "\n" in value or "\r" in value:
        raise ValueError(f"{label}: no line breaks allowed")
    if t != "secret":
        value = value.strip()
    if value == "" and t != "secret":
        return None             # an empty value clears the setting
    if t == "bool":
        if value not in ("true", "false"):
            raise ValueError(f"{label}: must be true or false")
    elif t == "int":
        if not re.fullmatch(r"-?\d+", value):
            raise ValueError(f"{label}: must be a whole number")
        n = int(value)
        if "min" in f and n < f["min"]:
            raise ValueError(f"{label}: must be at least {f['min']}")
        if "max" in f and n > f["max"]:
            raise ValueError(f"{label}: must be at most {f['max']}")
    elif t == "enum":
        allowed = [o[0] for o in f["options"]]
        if value not in allowed:
            raise ValueError(f"{label}: must be one of {', '.join(a for a in allowed if a)}")
    elif t == "size":
        if not SIZE_RE.match(value):
            raise ValueError(f"{label}: use a whole number with K, M or G, like 40G or 500M")
    if "pattern" in f and value and not re.search(f["pattern"], value):
        raise ValueError(f"{label}: '{value}' doesn't look right")
    if "minlength" in f and value and len(value) < f["minlength"]:
        raise ValueError(f"{label}: must be at least {f['minlength']} characters")
    if key == "AP_PASS" and value == "password":
        raise ValueError(f"{label}: choose something other than 'password'")
    return value


# ---------------------------------------------------------------------------
# Persisting: the root filesystem is read-only after setup
# ---------------------------------------------------------------------------

def config_path():
    p = os.environ.get("DASHCAM_SETTINGS_FILE")
    if p:
        return p
    if not os.path.exists(CONFIG_FILE) and os.path.exists(OLD_CONFIG_FILE):
        return os.path.realpath(OLD_CONFIG_FILE)
    return os.path.realpath(CONFIG_FILE) if os.path.islink(CONFIG_FILE) else CONFIG_FILE


def no_remount():
    return os.environ.get("DASHCAM_SETTINGS_NO_REMOUNT") == "1"


def mount_of(path):
    """(mountpoint, read_only) of the filesystem holding path."""
    d = path if os.path.isdir(path) else os.path.dirname(path) or "/"
    while not os.path.exists(d):
        d = os.path.dirname(d)
    out = subprocess.run(["findmnt", "-n", "-o", "TARGET,OPTIONS", "--target", d],
                         capture_output=True, text=True, timeout=10).stdout.split()
    if len(out) < 2:
        return "/", False
    return out[0], "ro" in out[1].split(",")


@contextlib.contextmanager
def lock():
    path = LOCK_FILE if os.access(os.path.dirname(LOCK_FILE), os.W_OK) else \
        os.path.join(tempfile.gettempdir(), "dashcam-settings.lock")
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextlib.contextmanager
def writable(paths, notes):
    """Make the filesystems holding paths writable for the block, and put
    each one that was read-only back afterwards. notes collects anything the
    user should know (e.g. a filesystem that couldn't be made read-only)."""
    remounted = []
    if not no_remount():
        seen = set()
        for p in paths:
            mnt, ro = mount_of(p)
            if mnt in seen:
                continue
            seen.add(mnt)
            if ro:
                r = subprocess.run(["mount", "-o", "remount,rw", mnt],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    raise OSError(f"couldn't make {mnt} writable: {r.stderr.strip()}")
                remounted.append(mnt)
    try:
        yield
    finally:
        if remounted:
            subprocess.run(["sync"], timeout=60)
        for mnt in reversed(remounted):
            for attempt in range(5):
                r = subprocess.run(["mount", "-o", "remount,ro", mnt],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode == 0:
                    break
                time.sleep(1)
            else:
                notes.append(f"{mnt} is still writable ({r.stderr.strip() or 'busy'}); "
                             "it goes back to read-only at the next reboot.")


def backup(path, text):
    d = os.environ.get("DASHCAM_SETTINGS_BACKUPS", BACKUP_DIR)
    if not d:
        return None
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.join(d, f"{os.path.basename(path)}.{stamp}")
        # two saves in the same second each keep their own backup
        dest, n = base, 1
        while True:
            try:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                n += 1
                dest = f"{base}-{n}"
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        prefix = os.path.basename(path) + "."
        old = sorted((n for n in os.listdir(d) if n.startswith(prefix)),
                     key=lambda n: os.path.getmtime(os.path.join(d, n)))
        for n in old[:-BACKUPS_KEPT]:
            os.unlink(os.path.join(d, n))
        return dest
    except OSError:
        return None


def check_sources(path):
    """Raise ValueError unless bash can source path (as setup's safesource)."""
    r = subprocess.run(["bash", "-eu", "-c", 'source "$1"', "_", path], capture_output=True,
                       text=True, timeout=20, cwd="/")
    if r.returncode != 0:
        raise ValueError("the new settings file wouldn't load: " + (r.stderr.strip() or "error"))


def write_config(path, text, notes):
    """Atomically replace path with text."""
    d = os.path.dirname(path) or "."
    st = os.stat(path) if os.path.exists(path) else None
    with writable([path], notes):
        fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=d)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, st.st_mode & 0o7777 if st else 0o600)
            if st and os.geteuid() == 0:
                os.chown(tmp, st.st_uid, st.st_gid)
            check_sources(tmp)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def read_text(path):
    try:
        with open(path) as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


# ---------------------------------------------------------------------------
# get / set
# ---------------------------------------------------------------------------

def lookup(parsed, key):
    """The entry bash ends up with for key: its own, else an old name's."""
    if key in parsed:
        return parsed[key]
    for old in ALIASES.get(key, []):
        if old in parsed:
            return parsed[old]
    return None


def current_values(text):
    """(values, other) for the browser: values of the known options, and of
    other variables in the file. Secrets only say whether they're set."""
    parsed = parse_config(text)
    values = {}
    for key, f in FIELDS.items():
        entry = lookup(parsed, key)
        if entry is None:
            continue
        if f["type"] == "secret":
            values[key] = {"set": entry["value"] != ""}
        else:
            v = entry["value"]
            if f["type"] == "array" and isinstance(v, str):
                v = [v]
            values[key] = {"value": v, "dynamic": entry["dynamic"]}
    other = {}
    for k, e in parsed.items():
        if k in FIELDS or k in OLD_NAMES:
            continue
        if SECRET_NAME_RE.search(k):
            other[k] = {"set": e["value"] != ""}
        else:
            other[k] = {"value": e["value"], "dynamic": e["dynamic"]}
    return values, other


def web_get():
    path = config_path()
    text = read_text(path)
    values, other = current_values(text)
    mnt, ro = (os.path.dirname(path), False) if no_remount() else mount_of(path)
    return {
        "groups": GROUPS,
        "values": values,
        "other": other,
        "file": {"path": path, "exists": os.path.exists(path), "read_only_fs": ro,
                 "mountpoint": mnt},
        "setup_running": setup_running(),
        "network_manager": has_network_manager(),
        "wifi_backend": wifi_backend_summary(),
        "bluetooth": shutil.which("bluetoothctl") is not None,
    }


def save(changes):
    """Validate and write changes ({KEY: value|None}). Returns a summary."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("nothing to save")
    clean = {}
    for key, value in changes.items():
        clean[key] = validate(key, value)
    if setup_running():
        # setup reads the file and remounts / itself; wait for it
        raise ValueError("setup is running; save again when it's finished")
    path = config_path()
    notes = []
    with lock():
        old = read_text(path)
        new = apply_changes(old, clean)
        if new == old:
            return {"changed": [], "apply": [], "notes": ["Nothing changed."]}
        backup_path = backup(path, old) if old else None
        write_config(path, new, notes)
    before, after = parse_config(old), parse_config(new)
    changed = sorted(k for k in clean
                     if (lookup(before, k) or {}).get("value") != (lookup(after, k) or {}).get("value"))
    applies = sorted({FIELDS.get(k, {}).get("apply", "setup") for k in changed})
    if "SSID" in changed or "WIFIPASS" in changed:
        notes.extend(sync_primary_wifi(new))
    if backup_path:
        notes.append(f"Previous settings saved as {backup_path}.")
    return {"changed": changed, "apply": applies, "notes": notes}


def sync_primary_wifi(text):
    """Add the SSID/WIFIPASS network from the config to the saved networks."""
    parsed = parse_config(text)
    ssid = parsed.get("SSID") or {}
    psk = parsed.get("WIFIPASS") or {"value": "", "dynamic": False}
    if not ssid.get("value") or not isinstance(ssid["value"], str):
        return []
    if ssid["dynamic"] or psk["dynamic"] or not isinstance(psk["value"], str):
        return ["The Wi-Fi name or password is a shell expression, so the network wasn't added "
                "to the saved networks; re-run setup, or add it under Saved networks."]
    ssid, psk = ssid["value"], psk["value"]
    try:
        wifi_add({"ssid": ssid, "password": psk})
        return [f"Saved Wi-Fi network '{ssid}'; the board joins it when it's in range."]
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        return [f"Couldn't add Wi-Fi network '{ssid}': {e}"]


# ---------------------------------------------------------------------------
# Applying: restart the service, re-run setup
# ---------------------------------------------------------------------------

def unit_active(unit):
    if not shutil.which("systemctl"):
        return False
    r = subprocess.run(["systemctl", "is-active", "--quiet", unit + ".service"],
                       capture_output=True, timeout=10)
    return r.returncode == 0


def setup_running():
    return unit_active(SETUP_UNIT)


def setup_finished():
    return any(os.path.exists(os.path.join(BOOT_DIR, f"{p}_SETUP_FINISHED"))
               for p in ("DASHCAM_USB", "TESLAUSB"))


# archiveloop checks the drive images (fsck) when it starts, which is only
# safe while the car doesn't have them: at boot the gadget isn't up yet, but
# on a restart it is. So take the drives from the car first, as at boot;
# archiveloop gives them back once they're checked.
RESTART_SCRIPT = (f"systemctl stop {SERVICE}; "
                  f"/root/bin/disable_gadget.sh || true; "
                  f"systemctl start {SERVICE}")


def run_unit(unit, argv, env=()):
    """Start argv as a transient systemd unit, so it outlives this request
    (and the web server, if setup restarts it)."""
    r = subprocess.run(["systemd-run", "--unit", unit, "--collect", "--setenv=HOME=/root",
                        *[f"--setenv={e}" for e in env], *argv],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise OSError(r.stderr.strip() or f"couldn't start {unit}")


def apply(action):
    if action == "restart":
        if unit_active(RESTART_UNIT):
            raise ValueError("the service is already restarting")
        if setup_running():
            raise ValueError("setup is running; it restarts the board when it's done")
        run_unit(RESTART_UNIT, ["/bin/bash", "-c", RESTART_SCRIPT])
        return {"ok": True, "message": "The Dashcam USB service is restarting with the new "
                                       "settings. The car gets its drives back once they've "
                                       "been checked."}
    if action == "update":
        if setup_running():
            raise ValueError("setup is already running")
        if not setup_finished():
            raise ValueError("setup hasn't finished on this board; finish it before updating")
        if not os.path.exists(SETUP_SCRIPT):
            raise OSError(f"{SETUP_SCRIPT} not found")
        run_unit(SETUP_UNIT, ["/bin/bash", SETUP_SCRIPT, "upgrade"])
        return {"ok": True, "message": "Updating: setup is fetching the latest version and will "
                                       "reboot the board when it's done. Follow it in Logs › "
                                       "Setup Log."}
    if action == "setup":
        if setup_running():
            raise ValueError("setup is already running")
        if not os.path.exists(SETUP_SCRIPT):
            raise OSError(f"{SETUP_SCRIPT} not found")
        if setup_finished():
            # the supported way to re-run setup on a finished board: stops
            # archiving, makes / writable, runs setup and reboots
            run_unit(SETUP_UNIT, ["/bin/bash", SETUP_SCRIPT, "upgrade"])
            return {"ok": True, "message": "Setup is running (it fetches the latest scripts "
                                           "first). The board reboots when it's done; follow it "
                                           "in Logs › Setup Log."}
        run_unit(SETUP_UNIT, ["/bin/bash", SETUP_SCRIPT], env=["NO_REBOOT_PROMPT=1"])
        return {"ok": True, "message": "Setup is running; follow it in Logs › Setup Log."}
    raise ValueError(f"unknown action {action}")


# ---------------------------------------------------------------------------
# Following setup from the web UI
# ---------------------------------------------------------------------------
# The update dialog polls setup-log with the cursor of the last line it has
# and gets what setup's unit wrote since (its stdout and stderr, which hold
# more than the setup log file: apt, git, ...). Without a cursor it starts at
# the beginning of the running setup. It also says whether setup is still
# running, whether the board is shutting down, and the boot ID, so the page
# can tell a reboot from the web server restarting during setup.

SETUP_LOG_BATCH = 1500          # lines per answer; "more" says there are others
REBOOT_WAIT_DEFAULT = 90        # seconds, when this boot's timing isn't known
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def systemctl_show(unit, prop):
    r = subprocess.run(["systemctl", "show", "--value", "-p", prop, unit],
                       capture_output=True, text=True, timeout=10)
    return r.stdout.strip() if r.returncode == 0 else ""


def system_state():
    """systemctl is-system-running: "stopping" once a reboot has begun."""
    r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True,
                       timeout=10)
    return r.stdout.strip()


def reboot_wait():
    """How long the page should wait after the board goes down before it
    looks for it again: the time this boot took to reach multi-user.target,
    plus shutting down and the firmware's part, which the kernel's clock
    doesn't see."""
    try:
        us = int(systemctl_show("multi-user.target", "ActiveEnterTimestampMonotonic") or 0)
    except ValueError:
        us = 0
    if us <= 0:
        return REBOOT_WAIT_DEFAULT
    return max(45, min(180, round(us / 1e6) + 30))


def journal_message(msg):
    """A journal MESSAGE as one display line. journalctl -o json gives
    messages with control characters (the "rebooting in 5 seconds\\r"
    countdown) as byte arrays; a carriage return overwrites the line, so the
    last part is what a terminal would show."""
    if isinstance(msg, list):
        msg = bytes(b & 0xFF for b in msg if isinstance(b, int)).decode("utf-8", "replace")
    if not isinstance(msg, str):
        return ""
    parts = [p for p in ANSI_RE.sub("", msg).split("\r") if p.strip()]
    return parts[-1].rstrip() if parts else ""


def setup_log(body):
    cursor = body.get("cursor") if isinstance(body, dict) else None
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 1024
                               or any(c in cursor for c in "\n\0")):
        raise ValueError("bad cursor")
    unit = SETUP_UNIT + ".service"
    running = setup_running()
    out = {"running": running, "system": system_state(), "boot_id": boot_id()}
    argv = ["journalctl", "--no-pager", "-o", "json", "--output-fields=MESSAGE"]
    if cursor:
        argv += ["-u", unit, "--after-cursor", cursor]
    else:
        invocation = systemctl_show(unit, "InvocationID") if running else ""
        if invocation:
            # this run only: its output, and systemd's lines about it
            argv += [f"_SYSTEMD_INVOCATION_ID={invocation}", "+", f"INVOCATION_ID={invocation}"]
        else:
            argv += ["-u", unit, "-b", "-n", "300"]
        out["reboot_wait"] = reboot_wait()
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise OSError(r.stderr.strip() or "journalctl failed")
    lines, last, more = [], cursor, False
    for raw in r.stdout.splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if len(lines) >= SETUP_LOG_BATCH:
            more = True
            break
        last = entry.get("__CURSOR") or last
        msg = journal_message(entry.get("MESSAGE"))
        if msg:
            try:
                t = round(int(entry.get("__REALTIME_TIMESTAMP")) / 1e6, 3)
            except (TypeError, ValueError):
                t = None
            lines.append({"t": t, "m": msg})
    out.update(lines=lines, cursor=last, more=more)
    return out


# ---------------------------------------------------------------------------
# Software update
# ---------------------------------------------------------------------------

def read_version_file(path=None):
    """What setup last installed ({"repo", "repo_name", "branch", "commit",
    "installed"}), or None on a board set up before setup wrote it."""
    text = read_text(path or VERSION_FILE)
    if not text:
        return None
    raw = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            raw[k.strip()] = v.strip()
    commit = raw.get("COMMIT", "")
    try:
        installed = int(raw.get("INSTALLED", ""))
    except ValueError:
        installed = None
    return {"repo": raw.get("REPO", ""), "repo_name": raw.get("REPO_NAME", "") or "bmwUSB",
            "branch": raw.get("BRANCH", ""),
            "commit": commit if re.fullmatch(r"[0-9a-f]{40}", commit) else "",
            "installed": installed}


def update_source(parsed=None):
    """Where an update would come from, as setup works it out (envsetup.sh):
    {"repo", "repo_name", "branch"}."""
    if parsed is None:
        parsed = parse_config(read_text(config_path()))

    def val(key, default):
        e = parsed.get(key)
        v = e["value"] if e else ""
        if isinstance(v, list):
            v = " ".join(v)
        return v or default

    branch = val("BRANCH", "main-dev")
    if val("SNAPSHOTS_ENABLED", "true") != "true":
        branch = "no-snapshots"
    return {"repo": val("REPO", "gwmullin"), "repo_name": val("REPO_NAME", "bmwUSB"),
            "branch": branch}


def version_info():
    return {"installed": read_version_file(), "source": update_source(),
            "setup_finished": setup_finished(), "setup_running": setup_running()}


def github_get(path):
    req = urllib.request.Request(GITHUB_API + path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "dashcam-usb"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError(f"GitHub doesn't know that repository, branch or commit ({path})")
        if e.code in (403, 429):
            raise ValueError("GitHub's rate limit for this network was reached; try again later")
        raise OSError(f"GitHub answered HTTP {e.code}")
    except urllib.error.URLError as e:
        raise OSError(f"couldn't reach GitHub (is the board online?): {e.reason}")


def commit_summary(c):
    commit = c.get("commit") or {}
    who = commit.get("committer") or commit.get("author") or {}
    return {"sha": c.get("sha", ""), "message": (commit.get("message") or "").split("\n")[0],
            "date": who.get("date", "")}


def update_check():
    """Compare what's installed with the update source's branch on GitHub."""
    info = version_info()
    src, inst = info["source"], info["installed"]
    q = urllib.parse.quote
    base = f"/repos/{q(src['repo'])}/{q(src['repo_name'])}"
    latest = commit_summary(github_get(f"{base}/commits/{q(src['branch'], safe='')}"))
    out = dict(info, latest=latest, ahead_by=None, behind_by=None, commits=[])
    same_repo = inst and (inst["repo"], inst["repo_name"]) == (src["repo"], src["repo_name"])
    if inst and inst["commit"] and same_repo:
        if inst["commit"] == latest["sha"]:
            out.update(ahead_by=0, behind_by=0, status="up-to-date")
            return out
        cmp = github_get(f"{base}/compare/{inst['commit']}...{latest['sha']}")
        out["ahead_by"] = cmp.get("ahead_by")
        out["behind_by"] = cmp.get("behind_by")
        # newest first, at most 30
        out["commits"] = [commit_summary(c) for c in reversed(cmp.get("commits") or [])][:30]
        out["status"] = "available" if out["ahead_by"] else "up-to-date"
    else:
        # installed before setup recorded its version, or from somewhere else
        out["status"] = "unknown"
    return out


# ---------------------------------------------------------------------------
# Wi-Fi
# ---------------------------------------------------------------------------

def has_network_manager():
    if not shutil.which("nmcli"):
        return False
    r = subprocess.run(["nmcli", "-t", "-f", "RUNNING", "general"], capture_output=True,
                       text=True, timeout=10)
    return r.returncode == 0 and r.stdout.strip() == "running"


def nm_split(line):
    """Split one line of nmcli -t -e yes output on unescaped colons."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def wifi_iface():
    """The Wi-Fi client interface (not the board's own access point, ap0)."""
    try:
        for n in sorted(os.listdir("/sys/class/net")):
            if n != "ap0" and os.path.isdir(f"/sys/class/net/{n}/wireless"):
                return n
    except OSError:
        pass
    return None


def dbm_to_percent(dbm):
    return max(0, min(100, 2 * (dbm + 100)))


def parse_iw_scan(out):
    nets, cur = [], None
    for line in out.splitlines():
        s = line.strip()
        if line.startswith("BSS "):
            cur = {"ssid": "", "signal": 0, "security": "", "in_use": "-- associated" in line,
                   "freq": None}
            nets.append(cur)
        elif cur is None:
            continue
        elif s.startswith("SSID:"):
            cur["ssid"] = s[5:].strip()
        elif s.startswith("signal:"):
            with contextlib.suppress(ValueError):
                cur["signal"] = dbm_to_percent(float(s.split()[1]))
        elif s.startswith("freq:"):
            with contextlib.suppress(ValueError):
                cur["freq"] = int(float(s.split()[1]))
        elif s.startswith("RSN:"):
            cur["security"] = "WPA2"
        elif s.startswith("WPA:") and not cur["security"]:
            cur["security"] = "WPA"
    return nets


def wifi_scan():
    nets = []
    if has_network_manager():
        out = subprocess.run(["nmcli", "-t", "-e", "yes", "-f", "IN-USE,SSID,SIGNAL,SECURITY,FREQ",
                              "device", "wifi", "list", "--rescan", "yes"],
                             capture_output=True, text=True, timeout=40).stdout
        for line in out.splitlines():
            f = nm_split(line)
            if len(f) < 5:
                continue
            with contextlib.suppress(ValueError):
                nets.append({"ssid": f[1], "signal": int(f[2] or 0),
                             "security": "" if f[3] in ("", "--") else f[3],
                             "in_use": f[0].strip() == "*",
                             "freq": int(re.sub(r"\D", "", f[4]) or 0) or None})
    else:
        iface = wifi_iface()
        if not iface or not shutil.which("iw"):
            raise OSError("no Wi-Fi interface or scanning tool found")
        subprocess.run(["ip", "link", "set", iface, "up"], capture_output=True, timeout=10)
        r = subprocess.run(["iw", "dev", iface, "scan"], capture_output=True, text=True, timeout=40)
        if r.returncode != 0:
            raise OSError(r.stderr.strip() or "scan failed")
        nets = parse_iw_scan(r.stdout)
    # one entry per network name, strongest first
    best = {}
    for n in nets:
        if not n["ssid"]:
            continue
        cur = best.get(n["ssid"])
        if cur is None:
            best[n["ssid"]] = n
            continue
        in_use = cur["in_use"] or n["in_use"]
        if n["signal"] > cur["signal"]:
            best[n["ssid"]] = cur = n
        cur["in_use"] = in_use
    saved = {s["ssid"] for s in wifi_saved()}
    out = sorted(best.values(), key=lambda n: (not n["in_use"], -n["signal"], n["ssid"].lower()))
    for n in out:
        n["saved"] = n["ssid"] in saved
    return out


WPA_CONF = "/etc/wpa_supplicant/wpa_supplicant.conf"
WPA_HEADER = ["ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev", "update_config=1"]
NETPLAN_WIFI_FILE = "/etc/netplan/60-dashcam-usb-wifi.yaml"
IWD_DIR = "/var/lib/iwd"


def wifi_backend():
    """How this board keeps its saved Wi-Fi networks (see netcaps.py):
    {"kind": networkmanager|netplan|wpa_supplicant|iwd|none, "store", "iface", ...}."""
    if has_network_manager():
        return {"kind": "networkmanager", "store": "NetworkManager", "iface": wifi_iface()}
    if netcaps is None:
        # an install from before netcaps.py: what this script always did
        return {"kind": "wpa_supplicant", "store": WPA_CONF, "iface": wifi_iface(), "legacy": True}
    b = netcaps.wifi_backend()
    if b["kind"] == "wpa_supplicant" and b.get("legacy"):
        b["store"] = WPA_CONF
    elif b["kind"] == "netplan":
        b["store"] = NETPLAN_WIFI_FILE
    elif b["kind"] == "iwd":
        b["store"] = IWD_DIR
    return b


def connected_ssid(iface):
    if not iface or not shutil.which("iw"):
        return None
    r = subprocess.run(["iw", "dev", iface, "link"], capture_output=True, text=True, timeout=10)
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        s = line.strip()
        if s.startswith("SSID:"):
            return s[5:].strip()
    return None


def check_wifi_body(body):
    ssid = body.get("ssid")
    password = body.get("password") or ""
    if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32 or "\n" in ssid:
        raise ValueError("a network name of 1-32 bytes is needed")
    if not isinstance(password, str) or "\n" in password:
        raise ValueError("bad password")
    if password and not (8 <= len(password) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", password)):
        raise ValueError("Wi-Fi passwords are 8-63 characters")
    return ssid, password


# -- wpa_supplicant (dhcpcd, ifupdown, networkd with wpa_supplicant@IFACE) ----

def wpa_networks(text):
    """[(start, end, ssid)] line ranges of the network={} blocks."""
    out, lines, start, ssid = [], text.splitlines(), None, None
    for i, l in enumerate(lines):
        s = l.strip()
        if s.startswith("network={"):
            start, ssid = i, None
        elif start is not None and s.startswith("ssid="):
            v = s[5:]
            if v.startswith('"') and v.endswith('"') and len(v) >= 2:
                ssid = v[1:-1]
            else:                       # hex-encoded
                try:
                    ssid = bytes.fromhex(v).decode()
                except ValueError:
                    ssid = v
        elif start is not None and s == "}":
            out.append((start, i, ssid or ""))
            start = None
    return out


def wpa_reconfigure(iface):
    argv = ["wpa_cli", "-i", iface, "reconfigure"] if iface else ["wpa_cli", "reconfigure"]
    return subprocess.run(argv, capture_output=True, text=True, timeout=15)


def wpa_saved(b):
    current = connected_ssid(b.get("iface"))
    return [{"id": ssid, "name": ssid, "ssid": ssid, "active": bool(current) and ssid == current,
             "access_point": False}
            for _, _, ssid in wpa_networks(read_text(b["store"]))]


def wpa_add(b, ssid, password, hidden, notes):
    lines = [f'\tssid="{ssid}"'] if ssid.isprintable() and '"' not in ssid \
        else [f"\tssid={ssid.encode().hex()}"]
    if password:
        r = subprocess.run(["wpa_passphrase", ssid], input=password + "\n",
                           capture_output=True, text=True, timeout=10)
        psk = re.search(r"^\s*psk=([0-9a-f]{64})\s*$", r.stdout, re.M)
        if not psk:
            raise OSError("wpa_passphrase failed")
        lines.append(f"\tpsk={psk[1]}")
    else:
        lines.append("\tkey_mgmt=NONE")
    if hidden:
        lines.append("\tscan_ssid=1")
    path = b["store"]
    with lock(), writable([path], notes):
        text = read_text(path)
        # the older access point setup (hostapd-dnsmasq) brings the Wi-Fi up
        # through ifupdown's wpa-roam, which only knows networks tagged AP1
        if 'id_str="AP1"' in text:
            lines.append('\tid_str="AP1"')
        cur = text.splitlines()
        for start, end, s in reversed(wpa_networks(text)):
            if s == ssid:
                del cur[start:end + 1]
        if not cur:
            cur = list(WPA_HEADER)
        cur += [""] + ["network={"] + lines + ["}"]
        write_plain(path, "\n".join(cur) + "\n")
    wpa_reconfigure(b.get("iface"))


def wpa_remove(b, ssid, notes):
    path = b["store"]
    with lock(), writable([path], notes):
        text = read_text(path)
        cur = text.splitlines()
        for start, end, s in reversed(wpa_networks(text)):
            if s == ssid:
                del cur[start:end + 1]
        write_plain(path, "\n".join(cur) + "\n")
    wpa_reconfigure(b.get("iface"))


# -- netplan (with systemd-networkd) -----------------------------------------
# Networks added here go into their own netplan file, written as JSON (which
# netplan reads like any YAML). netplan merges it with the image's own files,
# so networks from those stay where they are.

def netplan_own(path):
    text = read_text(path)
    if not text.strip():
        return {}
    try:
        doc = json.loads(text)
    except ValueError:
        try:
            import yaml
            doc = yaml.safe_load(text)
        except Exception:  # noqa: BLE001 - ImportError or a YAML error
            raise OSError(f"{path} was changed by hand and can't be read here; edit it there") from None
    return doc if isinstance(doc, dict) else {}


def netplan_aps(doc, iface, create=False):
    if create:
        net = doc.setdefault("network", {})
        net.setdefault("version", 2)
        dev = net.setdefault("wifis", {}).setdefault(iface, {})
        dev.setdefault("dhcp4", True)
        return dev.setdefault("access-points", {})
    dev = ((doc.get("network") or {}).get("wifis") or {}).get(iface) or {}
    return dev.get("access-points") or {}


def netplan_other_files(b):
    own = os.path.realpath(b["store"])
    d = os.path.dirname(b["store"])
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith((".yaml", ".yml")))
    except OSError:
        return []
    return [p for p in (os.path.join(d, n) for n in names) if os.path.realpath(p) != own]


def netplan_saved(b):
    iface = b.get("iface")
    current = connected_ssid(iface)
    own = list(netplan_aps(netplan_own(b["store"]), iface))
    # every netplan file's networks end up in the generated wpa_supplicant config
    generated = [s for _, _, s in wpa_networks(read_text(b.get("generated") or f"/run/netplan/wpa-{iface}.conf"))]
    out = []
    for ssid in generated + [s for s in own if s not in generated]:
        if any(n["ssid"] == ssid for n in out):
            continue
        out.append({"id": ssid, "name": ssid, "ssid": ssid, "active": bool(current) and ssid == current,
                    "access_point": False})
    return out


def netplan_reload(iface, notes):
    r = subprocess.run(["netplan", "generate"], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise OSError("netplan generate failed: " + (r.stderr.strip() or "no answer"))
    # netplan's wpa_supplicant re-reads its config without dropping the
    # connection; if it can't be reached, apply everything
    if iface and wpa_reconfigure(iface).returncode == 0:
        return
    r = subprocess.run(["netplan", "apply"], capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        notes.append("Saved, but netplan apply failed: " + (r.stderr.strip() or "no answer"))


def netplan_add(b, ssid, password, hidden, notes):
    iface = b.get("iface")
    path = b["store"]
    with lock(), writable([path], notes):
        doc = netplan_own(path)
        ap = {}
        if password:
            ap["password"] = password
        if hidden:
            ap["hidden"] = True
        netplan_aps(doc, iface, create=True)[ssid] = ap
        write_plain(path, json.dumps(doc, indent=2) + "\n")
    netplan_reload(iface, notes)


def netplan_remove(b, ssid, notes):
    iface = b.get("iface")
    path = b["store"]
    changed = []
    with lock(), writable([path], notes):
        doc = netplan_own(path)
        aps = netplan_aps(doc, iface)
        if ssid in aps:
            del aps[ssid]
            write_plain(path, json.dumps(doc, indent=2) + "\n")
            changed.append(path)
        for other in netplan_other_files(b):
            text = read_text(other)
            if ssid not in text:
                continue
            try:
                import yaml
            except ImportError:
                raise ValueError(f"'{ssid}' is set in {other}; remove it there "
                                 "(python3-yaml isn't installed to edit it from here)") from None
            odoc = yaml.safe_load(text) or {}
            found = False
            for dev in ((odoc.get("network") or {}).get("wifis") or {}).values():
                if isinstance(dev, dict) and ssid in (dev.get("access-points") or {}):
                    del dev["access-points"][ssid]
                    found = True
            if found:
                backup(other, text)
                write_plain(other, yaml.safe_dump(odoc, default_flow_style=False, sort_keys=False))
                changed.append(other)
                notes.append(f"Removed '{ssid}' from {other} (a copy of the old file is in "
                             f"{os.environ.get('DASHCAM_SETTINGS_BACKUPS', BACKUP_DIR) or 'nowhere'}).")
    if not changed:
        raise ValueError(f"'{ssid}' isn't in any netplan file this page can change")
    netplan_reload(iface, notes)


# -- iwd ----------------------------------------------------------------------
# iwd keeps one file per network in /var/lib/iwd and notices changes itself.

IWD_EXTS = (".psk", ".open", ".8021x")


def iwd_name(ssid):
    if re.fullmatch(r"[A-Za-z0-9 _-]+", ssid):
        return ssid
    return "=" + ssid.encode().hex()


def iwd_files(d):
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        base, ext = os.path.splitext(n)
        if ext not in IWD_EXTS:
            continue
        if base.startswith("="):
            try:
                ssid = bytes.fromhex(base[1:]).decode()
            except ValueError:
                continue
        else:
            ssid = base
        out.append((ssid, os.path.join(d, n)))
    return out


def iwd_saved(b):
    current = connected_ssid(b.get("iface"))
    seen, out = set(), []
    for ssid, _ in iwd_files(b["store"]):
        if ssid in seen:
            continue
        seen.add(ssid)
        out.append({"id": ssid, "name": ssid, "ssid": ssid, "active": bool(current) and ssid == current,
                    "access_point": False})
    return out


def iwd_add(b, ssid, password, hidden, notes):
    d = b["store"]
    with lock(), writable([d], notes):
        for s, p in iwd_files(d):
            if s == ssid:
                os.unlink(p)
        parts = []
        if hidden:
            parts.append("[Settings]\nHidden=true\n")
        if password:
            key = "PreSharedKey" if re.fullmatch(r"[0-9a-fA-F]{64}", password) else "Passphrase"
            parts.append(f"[Security]\n{key}={password}\n")
        os.makedirs(d, exist_ok=True)
        write_plain(os.path.join(d, iwd_name(ssid) + (".psk" if password else ".open")),
                    "\n".join(parts))


def iwd_remove(b, ssid, notes):
    d = b["store"]
    with lock(), writable([d], notes):
        for s, p in iwd_files(d):
            if s == ssid:
                os.unlink(p)


# -- NetworkManager -----------------------------------------------------------

def nm_saved():
    out = subprocess.run(["nmcli", "-t", "-e", "yes", "-f", "NAME,UUID,TYPE,ACTIVE",
                          "connection", "show"], capture_output=True, text=True,
                         timeout=20).stdout
    nets = []
    for line in out.splitlines():
        f = nm_split(line)
        if len(f) < 4 or f[2] != "802-11-wireless":
            continue
        info = subprocess.run(["nmcli", "-t", "-g", "802-11-wireless.ssid,802-11-wireless.mode",
                               "connection", "show", f[1]], capture_output=True, text=True,
                              timeout=10).stdout.splitlines()
        ssid = info[0] if info else f[0]
        mode = info[1] if len(info) > 1 else ""
        nets.append({"id": f[1], "name": f[0], "ssid": ssid, "active": f[3] == "yes",
                     "access_point": mode == "ap"})
    return nets


def nm_add(ssid, password, hidden, connect, notes):
    existing = [n for n in nm_saved() if n["ssid"] == ssid and not n["access_point"]]
    # connection profiles live in /etc/NetworkManager/system-connections
    with lock(), writable(["/etc/NetworkManager/system-connections"], notes):
        if existing:
            uuid = existing[0]["id"]
            args = ["nmcli", "connection", "modify", uuid]
        else:
            uuid = None
            args = ["nmcli", "connection", "add", "type", "wifi", "con-name", ssid,
                    "ifname", "*", "ssid", ssid]
        args += ["connection.autoconnect", "yes"]
        if hidden is not None or not existing:
            args += ["802-11-wireless.hidden", "yes" if hidden else "no"]
        if password:
            args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise OSError(r.stderr.strip() or "nmcli failed")
        if uuid is None:
            m = re.search(r"\(([0-9a-fA-F-]{36})\)", r.stdout)
            uuid = m[1] if m else None
    if connect:
        r = subprocess.run(["nmcli", "connection", "up", *(["uuid", uuid] if uuid else ["id", ssid])],
                           capture_output=True, text=True, timeout=45)
        if r.returncode != 0:
            notes.append(f"Saved, but couldn't connect now: {r.stderr.strip() or 'no answer'}")


def nm_remove(ident, notes):
    with lock(), writable(["/etc/NetworkManager/system-connections"], notes):
        r = subprocess.run(["nmcli", "connection", "delete", "uuid", ident],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise OSError(r.stderr.strip() or "nmcli failed")


# -- dispatch -----------------------------------------------------------------

def no_wifi_backend(b):
    return OSError(b.get("reason") or "saved Wi-Fi networks can't be managed on this board")


def wifi_saved(b=None):
    b = b or wifi_backend()
    kind = b["kind"]
    if kind == "networkmanager":
        return nm_saved()
    if kind == "wpa_supplicant":
        return wpa_saved(b)
    if kind == "netplan":
        return netplan_saved(b)
    if kind == "iwd":
        return iwd_saved(b)
    return []


def wifi_add(body):
    ssid, password = check_wifi_body(body)
    # None: leave an existing network's setting alone
    hidden = None if body.get("hidden") is None else bool(body.get("hidden"))
    notes = []
    b = wifi_backend()
    kind = b["kind"]
    if kind == "networkmanager":
        nm_add(ssid, password, hidden, body.get("connect"), notes)
    elif kind == "wpa_supplicant":
        wpa_add(b, ssid, password, hidden, notes)
    elif kind == "netplan":
        netplan_add(b, ssid, password, hidden, notes)
    elif kind == "iwd":
        iwd_add(b, ssid, password, hidden, notes)
    else:
        raise no_wifi_backend(b)
    return {"ok": True, "notes": notes, "saved": wifi_saved(b)}


def write_plain(path, text):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=d)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def wifi_remove(body):
    ident = body.get("id")
    if not isinstance(ident, str) or not ident:
        raise ValueError("which network?")
    notes = []
    b = wifi_backend()
    saved = [n for n in wifi_saved(b) if n["id"] == ident]
    if not saved:
        raise ValueError("no such saved network")
    if saved[0]["access_point"]:
        raise ValueError("that's the board's own access point; change it under Access point")
    kind = b["kind"]
    if kind == "networkmanager":
        nm_remove(ident, notes)
    elif kind == "wpa_supplicant":
        wpa_remove(b, ident, notes)
    elif kind == "netplan":
        netplan_remove(b, ident, notes)
    elif kind == "iwd":
        iwd_remove(b, ident, notes)
    else:
        raise no_wifi_backend(b)
    return {"ok": True, "notes": notes, "saved": wifi_saved(b)}


def wifi_backend_summary():
    try:
        b = wifi_backend()
    except (OSError, subprocess.SubprocessError) as e:
        return {"kind": "none", "store": None, "reason": str(e)}
    return {k: b.get(k) for k in ("kind", "store", "reason", "stack", "iface")}


def network_info():
    """What the Settings › Network panel shows: netcaps' findings."""
    if netcaps is None:
        raise OSError("netcaps.py isn't installed; re-run setup")
    return netcaps.detect()


# ---------------------------------------------------------------------------
# Bluetooth (pairings live in /var/lib/bluetooth, moved to /mutable by setup)
# ---------------------------------------------------------------------------

MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def bmwobd():
    """bmwobd.py, installed next to this script by setup's archiving step."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        import bmwobd as mod  # noqa: E402
    except ImportError as e:
        raise OSError("the telemetry helper (bmwobd.py) isn't installed; it's installed by "
                      "setup when archiving is configured") from e
    return mod


def bt_listed(which):
    """Addresses bluetoothctl lists as Paired / Trusted."""
    for args in (["devices", which], [f"{which.lower()}-devices"]):
        r = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and "Invalid command" not in r.stdout:
            return {m[1].upper() for m in re.finditer(r"Device\s+([0-9A-Fa-f:]{17})", r.stdout)}
    return set()


def bt_scan(seconds):
    if not shutil.which("bluetoothctl"):
        raise OSError("Bluetooth (bluetoothctl) isn't installed")
    devices = bmwobd().bt_devices(seconds)
    paired = bt_listed("Paired")
    for d in devices:
        d["paired"] = d["address"] in paired
    return devices


def bt_pair(body):
    mac = str(body.get("address", "")).upper()
    if not MAC_RE.match(mac):
        raise ValueError("not a Bluetooth address")
    ok, text = bmwobd().bt_pair(mac, str(body.get("pin") or "1234"), ble=body.get("ble"))
    return {"ok": ok, "output": text}


def bt_remove(body):
    mac = str(body.get("address", "")).upper()
    if not MAC_RE.match(mac):
        raise ValueError("not a Bluetooth address")
    r = subprocess.run(["bluetoothctl", "remove", mac], capture_output=True, text=True, timeout=20)
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()[-500:]}


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def read_body():
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    body = json.loads(raw or "{}")
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    return body


def cmd_web(args):
    try:
        a = args.action
        if a == "get":
            out = web_get()
        elif a == "set":
            body = read_body()
            out = save(body.get("values", {}))
            out["settings"] = web_get()
        elif a == "wifi-scan":
            out = {"networks": wifi_scan()}
        elif a == "wifi-saved":
            out = {"saved": wifi_saved()}
        elif a == "wifi-add":
            out = wifi_add(read_body())
        elif a == "wifi-remove":
            out = wifi_remove(read_body())
        elif a == "network":
            out = network_info()
        elif a == "bt-scan":
            out = {"devices": bt_scan(args.seconds)}
        elif a == "bt-pair":
            out = bt_pair(read_body())
        elif a == "bt-remove":
            out = bt_remove(read_body())
        elif a == "apply":
            out = apply(read_body().get("action"))
        elif a == "setup-log":
            out = setup_log(read_body())
        elif a == "version":
            out = version_info()
        elif a == "update-check":
            out = update_check()
        else:
            raise ValueError(f"unknown action {a}")
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        print(json.dumps({"error": str(e)}))
        return 1
    except Exception as e:  # noqa: BLE001 - the browser gets an answer either way
        print(json.dumps({"error": f"internal error: {type(e).__name__}: {e}"}))
        return 1
    print(json.dumps(out))
    return 0


def cmd_get(args):
    parsed = parse_config(read_text(config_path()))
    e = parsed.get(args.key)
    if e is None:
        return 1
    v = e["value"]
    print(" ".join(v) if isinstance(v, list) else v)
    return 0


def cmd_set(args):
    changes = {}
    for item in args.assignments:
        key, sep, value = item.partition("=")
        if not sep:
            print(f"expected KEY=VALUE: {item}", file=sys.stderr)
            return 2
        changes[key] = value if value != "" else None
    try:
        out = save(changes)
    except (ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 1
    for n in out["notes"]:
        print(n)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("web", help="JSON interface for cgi-bin/settings.sh")
    p.add_argument("action", choices=["get", "set", "wifi-scan", "wifi-saved", "wifi-add",
                                      "wifi-remove", "network", "bt-scan", "bt-pair", "bt-remove", "apply",
                                      "setup-log", "version", "update-check"])
    p.add_argument("--seconds", type=float, default=8, help="Bluetooth scan time")
    p.set_defaults(func=cmd_web)
    p = sub.add_parser("get", help="print one setting")
    p.add_argument("key")
    p.set_defaults(func=cmd_get)
    p = sub.add_parser("set", help="change settings (KEY= clears one)")
    p.add_argument("assignments", nargs="+", metavar="KEY=VALUE")
    p.set_defaults(func=cmd_set)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
