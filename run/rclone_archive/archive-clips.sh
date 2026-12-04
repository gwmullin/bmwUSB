#!/bin/bash -eu

# read the setup variables again because arrays, like RCLONE_FLAGS, don't export to subshells/child scripts
source /root/bin/envsetup.sh

# Detailed upload log (/mutable/bmw.log); no-ops if the helper is missing.
# shellcheck source=../bmwlog.sh
if ! source "${BMWLOG_SH:-/root/bin/bmwlog.sh}" 2> /dev/null
then
  function upload_begin { :; }
  function upload_end { :; }
fi

flags=("-L" "--transfers=1")
if [[ -v RCLONE_FLAGS ]]
then
  flags+=("${RCLONE_FLAGS[@]}")
fi

while [ -n "${1+x}" ]
do
  if [ ! -s "$2" ]
  then
    # nothing in this list (e.g. raw clips with BMW_ARCHIVE_RAW=false)
    shift 2
    continue
  fi
  upload_begin "$1" "$2"
  rc=0
  rclone --config /root/.config/rclone/rclone.conf move "${flags[@]}" --files-from "$2" "$1" "$RCLONE_DRIVE:$RCLONE_PATH" >> "$LOG_FILE" 2>&1 || rc=$?
  upload_end "$rc"
  if [ "$rc" != "0" ]
  then
    exit "$rc"
  fi
  shift 2
done
