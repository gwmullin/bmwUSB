#! /bin/bash

shopt -s globstar nullglob extglob

# print shellcheck version so we know what Github uses
shellcheck -V

# SC1091 - Don't complain about not being able to find files that don't exist.
shellcheck --exclude=SC1091 \
           ./setup/pi/setup-dashcam-usb \
           ./setup/pi/setup-teslausb \
           ./pi-gen-sources/00-dashcam-usb-tweaks/files/rc.local \
           ./run/archiveloop \
           ./run/auto.dashcam-usb \
           ./run/awake_start \
           ./run/awake_stop \
           ./run/bmwlog.sh \
           ./run/dashcam-usb-ap \
           ./setup/pi/configure-ap.sh \
           ./run/mountimage \
           ./run/mountoptsforimage \
           ./run/remountfs_rw \
           ./run/send-push-message \
           ./run/temperature_monitor \
           ./run/waitforidle \
           ./www/html/cgi-bin/*.sh
