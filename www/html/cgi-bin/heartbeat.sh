#!/bin/bash

# The web UI's connection indicator asks this every few seconds, so it's
# cheap: no sudo, no subprocesses. The boot ID changes when the board
# reboots, which tells the page that a reboot it waited for has happened.

boot_id=""
uptime=0
read -r boot_id < /proc/sys/kernel/random/boot_id || true
read -r uptime _ < /proc/uptime || true

boot_id=${boot_id//[^0-9a-f-]/}
uptime=${uptime//[^0-9.]/}

printf 'HTTP/1.0 200 OK\r\nContent-type: application/json\r\nCache-Control: no-store\r\n\r\n'
printf '{"boot_id":"%s","uptime":%s}\n' "$boot_id" "${uptime:-0}"
