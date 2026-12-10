#!/bin/bash -eu

# Detailed upload log (/mutable/bmw.log); no-ops if the helper is missing.
# shellcheck source=../bmwlog.sh
if ! source "${BMWLOG_SH:-/root/bin/bmwlog.sh}" 2> /dev/null
then
  function upload_begin { :; }
  function upload_end { :; }
fi

function connectionmonitor {
  while true
  do
    for _ in {1..5}
    do
      if timeout 6 /root/bin/archive-is-reachable.sh "$ARCHIVE_SERVER"
      then
        # sleep and then continue outer loop
        sleep 5
        continue 2
      fi
      sleep 1
    done
    log "connection dead, killing archive-clips"
    # Since there can be a substantial delay before rsync deletes archived
    # source files, give it an opportunity to delete them before killing it
    # hard.
    killall rsync || true
    sleep 2
    killall -9 rsync || true
    kill -9 "$1" || true
    return
  done
}

connectionmonitor $$ &

# rsync's temp files may be left behind if the connection is lost,
# but rsync doesn't clean these up on subsequent runs. Putting
# them in a temp dir allows them to be easily cleaned up.
rsynctmp=".dashcam-usb-tmp"
rm -rf "$ARCHIVE_MOUNT/${rsynctmp:?}" || true
rm -rf "$ARCHIVE_MOUNT/.teslausbtmp" || true    # its name before the rename
mkdir -p "$ARCHIVE_MOUNT/$rsynctmp"

rm -f /tmp/archive-rsync-cmd.log /tmp/archive-error.log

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
  rsync -avhRL --remove-source-files --temp-dir="$rsynctmp" --no-perms --omit-dir-times --stats \
        --log-file=/tmp/archive-rsync-cmd.log --ignore-missing-args \
        --files-from="$2" "$1/" "$ARCHIVE_MOUNT" &> /tmp/rsynclog || rc=$?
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

rm -rf "$ARCHIVE_MOUNT/${rsynctmp:?}" || true

kill %1 || true
