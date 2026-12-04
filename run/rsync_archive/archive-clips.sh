#!/bin/bash -eu

# Detailed upload log (/mutable/bmw.log); no-ops if the helper is missing.
# shellcheck source=../bmwlog.sh
if ! source "${BMWLOG_SH:-/root/bin/bmwlog.sh}" 2> /dev/null
then
  function upload_begin { :; }
  function upload_end { :; }
fi

while [ -n "${1+x}" ]
do
  if [ ! -s "$2" ]
  then
    # nothing in this list (e.g. raw clips with BMW_ARCHIVE_RAW=false)
    shift 2
    continue
  fi
  upload_begin "$1" "$2" /tmp/archive-rsync-cmd.log
  rc=0
  rsync -avhRL --timeout=60 --remove-source-files --no-perms --omit-dir-times \
        --stats --log-file=/tmp/archive-rsync-cmd.log --ignore-missing-args \
        --files-from="$2" "$1" "$RSYNC_USER@$RSYNC_SERVER:$RSYNC_PATH" &> /tmp/rsynclog || rc=$?
  # 24: some files vanished before they could be transferred
  if [ "$rc" = "24" ]
  then
    rc=0
  fi
  upload_end "$rc" /tmp/rsynclog
  if [ "$rc" != "0" ]
  then
    cat /tmp/archive-rsync-cmd.log /tmp/rsynclog > /tmp/archive-error.log
    exit 1
  fi
  shift 2
done
