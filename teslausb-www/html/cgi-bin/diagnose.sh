#!/bin/bash

(sudo /root/bin/setup-dashcam-usb diagnose) &> /tmp/diagnostics.txt

"$(dirname "$0")/reload.sh" "Diagnostics refreshed"
