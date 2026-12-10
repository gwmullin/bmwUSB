#!/bin/bash

# JSON list of BMW Drive Recorder recordings for the web viewer.
# /root/bin isn't readable by www-data, so run bmwcam.py through sudo.

cat << EOF2
HTTP/1.0 200 OK
Content-type: application/json

EOF2
if ! sudo -n /root/bin/bmwcam.py weblist --compact 2> /dev/null
then
  echo '{"recordings":[]}'
fi
