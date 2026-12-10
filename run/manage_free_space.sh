#!/bin/bash -eu

if [ "${BASH_SOURCE[0]}" != "$0" ]
then
  echo "${BASH_SOURCE[0]} must be executed, not sourced"
  return 1 # shouldn't use exit when sourced
fi

if [ "${FLOCKED:-}" != "$0" ]
then
  mkdir -p /backingfiles/snapshots
  if FLOCKED="$0" flock -E 99 /backingfiles/snapshots "$0" "$@" || case "$?" in
  99) echo "failed to lock snapshots dir"
      exit 99
      ;;
  *)  exit $?
      ;;
  esac
  then
    # success
    exit 0
  fi
fi

readonly composed_root=/backingfiles/bmw_composed

# Detailed BMW log (/mutable/bmw.log); a no-op if the helper is missing.
# shellcheck source=bmwlog.sh
if ! source "${BMWLOG_SH:-/root/bin/bmwlog.sh}" 2> /dev/null
then
  function bmwlog { :; }
fi

# Print the oldest BMW composite (relative to $composed_root), preferring ones
# that have already been uploaded. Composites are named <date>_<time>_..., so
# sorting by file name sorts by age.
function oldest_composite {
  local -r uploaded="$composed_root/.uploaded"
  local f
  if [ -s "$uploaded" ]
  then
    while IFS= read -r f
    do
      [ -f "$composed_root/$f" ] && printf '%s\t%s\n' "${f##*/}" "$f"
    done < "$uploaded" | sort | head -1 | cut -f2
  fi | grep . && return
  (cd "$composed_root" 2> /dev/null && find BMWComposed -type f -name '*.mp4' -printf '%f\t%p\n') | sort | head -1 | cut -f2
}

function delete_oldest_composite {
  local victim
  victim=$(oldest_composite)
  if [ -z "$victim" ]
  then
    return 1
  fi
  local size
  size=$(stat --format=%s "$composed_root/$victim" 2> /dev/null || echo 0)
  if grep -qxF "$victim" "$composed_root/.uploaded" 2> /dev/null
  then
    log "low space, deleting uploaded BMW composite $victim"
    bmwlog freespace "low space, deleting uploaded BMW composite $victim ($((size / 1000000)) MB)"
  else
    log "Warning: low space, deleting BMW composite $victim, which hasn't been uploaded"
    bmwlog freespace "WARNING: low space, deleting BMW composite $victim ($((size / 1000000)) MB)," \
      "which hasn't been uploaded"
  fi
  rm -f "$composed_root/$victim" "$composed_root/.sources/$victim.json"
  # and its telemetry sidecars (bmwobd.py)
  rm -f "$composed_root/${victim%_Composite.mp4}_Telemetry.json" "$composed_root/${victim%.mp4}.srt"
  find "$composed_root/BMWComposed" "$composed_root/.sources" -mindepth 1 -type d -empty -delete 2> /dev/null || true
}

function manage_free_space {
  # Try to make free space equal to 10 GB plus three percent of the total
  # available space. This should be enough to hold the next hour of
  # recordings without completely filling up the filesystem.
  # Raw footage goes first: old snapshots are deleted down to the newest
  # one, and only then BMW composites, uploaded ones first.
  # todo: this could be put in a background task and with a lower free
  # space requirement, to delete old snapshots just before running out
  # of space and thus make better use of space
  local reserve="$1"
  while true
  do
    local freespace
    freespace=$(eval "$(stat --file-system --format="echo \$((%f*%S))" /backingfiles/cam_disk.bin)")
    if [ "$freespace" -gt "$reserve" ]
    then
      exit 0
    fi
    # if there's only one snapshot then we likely just took it, so don't immediately delete it
    if [ "$(find /backingfiles/snapshots/ -name snap.bin 2> /dev/null | wc -l)" -lt 2 ]
    then
      if delete_oldest_composite
      then
        continue
      fi
      if ! stat /backingfiles/snapshots/snap-*/snap.bin > /dev/null 2>&1
      then
        log "Warning: low space for new snapshots, but no snapshots exist."
      else
        log "Warning: low space for new snapshots, but only one snapshot exists."
      fi
      log "Please use a larger storage medium or reduce CAM_SIZE"
      bmwlog freespace "WARNING: low space and nothing left to delete ($((freespace / 1000000)) MB free)"
      exit 1
    fi

    oldest=$(find /backingfiles/snapshots -maxdepth 1 -name 'snap-*' | sort | head -1)
    log "low space, deleting $oldest"
    bmwlog freespace "low space ($((freespace / 1000000)) MB free, want $((reserve / 1000000)) MB)," \
      "deleting snapshot $oldest; clips only in it are gone from the device"
    /root/bin/release_snapshot.sh "$oldest"
    rm -rf "$oldest"
  done
}

# This will normally be called with a value of "10G + 3% of total space",
# but default to 20G if not specified
manage_free_space "${1:-21474836480}"
