#!/bin/bash

"$(dirname "$0")/reload.sh" "Rebooting device"

sudo reboot &> /dev/null
