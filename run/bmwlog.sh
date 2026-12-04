# shellcheck shell=bash
# Helpers for the detailed BMW and upload log (/mutable/bmw.log, the
# "BMW Log" tab in the web UI). Sourced by archiveloop, the archive modules,
# make_snapshot.sh and manage_free_space.sh. bmwcam.py and bmwlive.py write
# to the same file (BMW_LOG_FILE). Every function here returns 0, so the
# callers' "bash -e" never stops on a logging problem.

export BMW_LOG_FILE="${BMW_LOG_FILE:-/mutable/bmw.log}"
export BMW_LOG_MAX_BYTES="${BMW_LOG_MAX_BYTES:-2000000}"

# Keep the newest half of the log once it passes BMW_LOG_MAX_BYTES.
function bmwlog_rotate () {
  local size
  size=$(stat --format=%s "$BMW_LOG_FILE" 2> /dev/null) || return 0
  if [ "$size" -gt "$BMW_LOG_MAX_BYTES" ]
  then
    local -r tmp="$BMW_LOG_FILE.tmp.$$"
    if tail -c "$((BMW_LOG_MAX_BYTES / 2))" "$BMW_LOG_FILE" 2> /dev/null | tail -n +2 > "$tmp" 2> /dev/null
    then
      mv -f "$tmp" "$BMW_LOG_FILE" 2> /dev/null || rm -f "$tmp"
    fi
  fi
  return 0
}

# bmwlog TAG MESSAGE...
function bmwlog () {
  local -r tag="$1"
  shift
  [ -n "$BMW_LOG_FILE" ] || return 0
  { echo "$(date): $tag: $*" >> "$BMW_LOG_FILE"; } 2> /dev/null || return 0
  bmwlog_rotate
}

# Append a file's lines to the log, each prefixed, at most MAX of them.
# bmwlog_lines TAG PREFIX FILE [MAX]
function bmwlog_lines () {
  local -r tag="$1" prefix="$2" file="$3" max="${4:-400}"
  [ -n "$BMW_LOG_FILE" ] && [ -s "$file" ] || return 0
  local -r now=$(date)
  local -i n
  n=$(wc -l < "$file")
  {
    head -n "$max" "$file" | sed "s|^|$now: $tag: $prefix|"
    if [ "$n" -gt "$max" ]
    then
      echo "$now: $tag: $prefix... $((n - max)) more line(s) not shown"
    fi
  } >> "$BMW_LOG_FILE" 2> /dev/null || true
  bmwlog_rotate
}

function human_bytes () {
  awk -v b="${1:-0}" 'BEGIN {
    split("B KB MB GB TB", u, " "); i = 1
    while (b >= 1000 && i < 5) { b /= 1000; i++ }
    printf (i == 1 ? "%d %s" : "%.1f %s"), b, u[i] }'
}

function now_seconds () {
  date +%s.%N
}

# Seconds since START (from now_seconds), with one decimal.
function seconds_since () {
  awk -v a="$1" -v b="$(now_seconds)" 'BEGIN { printf "%.1f", b - a }'
}

# Total size of the files in LIST (paths relative to ROOT), following links.
function list_bytes () {
  local -r root="$1" list="$2"
  (cd "$root" 2> /dev/null && xargs -d '\n' -a "$list" stat -L --format=%s -- 2> /dev/null) |
    awk '{ s += $1 } END { printf "%d", s }'
}

# How many files in LIST (relative to ROOT) are still there.
function list_remaining () {
  local -r root="$1" list="$2"
  local -i n=0
  local f
  while IFS= read -r f
  do
    if [ -e "$root/$f" ] || [ -L "$root/$f" ]
    then
      n=$((n + 1))
    fi
  done < "$list"
  echo "$n"
}

# A readable name for one of archiveloop's upload lists.
function upload_label () {
  case "${1##*/}" in
    sentry_files) echo "clips" ;;
    bmw_composed_files) echo "BMW composites" ;;
    triggers.txt) echo "trigger files" ;;
    *) echo "${1##*/}" ;;
  esac
}

# Call around each upload of an archive module's ROOT LIST pair:
#   upload_begin ROOT LIST [RSYNC_LOG_FILE]
#   ... upload ...
#   upload_end EXIT_CODE [RSYNC_STDOUT_FILE]
# The archive modules delete what they upload, so files still there
# afterwards weren't uploaded.
function upload_begin () {
  UPLOAD_ROOT="$1"
  UPLOAD_LIST="$2"
  UPLOAD_RSYNC_LOG="${3:-}"
  UPLOAD_LABEL=$(upload_label "$UPLOAD_LIST")
  UPLOAD_FILES=$(wc -l < "$UPLOAD_LIST" 2> /dev/null || echo 0)
  UPLOAD_BYTES=$(list_bytes "$UPLOAD_ROOT" "$UPLOAD_LIST")
  UPLOAD_RSYNC_LOG_LINES=0
  if [ -n "$UPLOAD_RSYNC_LOG" ] && [ -f "$UPLOAD_RSYNC_LOG" ]
  then
    UPLOAD_RSYNC_LOG_LINES=$(wc -l < "$UPLOAD_RSYNC_LOG")
  fi
  bmwlog upload "${ARCHIVE_SYSTEM:-archive}: uploading $UPLOAD_LABEL: $UPLOAD_FILES file(s)," \
    "$(human_bytes "$UPLOAD_BYTES") from $UPLOAD_ROOT"
  UPLOAD_START=$(now_seconds)
  return 0
}

function upload_end () {
  local -r rc="$1" stdout_file="${2:-}"
  local -r end=$(now_seconds)
  local secs
  secs=$(awk -v a="$UPLOAD_START" -v b="$end" 'BEGIN { printf "%.1f", b - a }')
  local -i left done_files
  left=$(list_remaining "$UPLOAD_ROOT" "$UPLOAD_LIST")
  done_files=$((UPLOAD_FILES - left))
  local rate
  rate=$(awk -v b="$UPLOAD_BYTES" -v s="$UPLOAD_START" -v e="$end" -v f="$UPLOAD_FILES" -v d="$done_files" \
    'BEGIN { t = e - s; if (t > 0 && f > 0 && d > 0) printf "%.2f MB/s", (b * d / f) / t / 1e6; else printf "n/a" }')
  local result="done"
  if [ "$rc" != "0" ]
  then
    result="FAILED (exit code $rc)"
  fi
  local summary="$done_files of $UPLOAD_FILES file(s) uploaded, ~$rate"
  if [ "$left" -gt 0 ]
  then
    summary+=" ($left still on the device)"
  fi
  bmwlog upload "${ARCHIVE_SYSTEM:-archive}: $UPLOAD_LABEL $result after ${secs}s: $summary"
  if [ -n "$stdout_file" ] && [ -s "$stdout_file" ]
  then
    # rsync --stats summary
    grep -E '^(Number of regular files transferred|Total transferred file size|Total bytes sent|Total bytes received)|bytes/sec|^rsync( error|:)' \
      "$stdout_file" > /tmp/bmwlog_stats.$$ 2> /dev/null || true
    bmwlog_lines upload "  rsync: " /tmp/bmwlog_stats.$$ 40
    rm -f /tmp/bmwlog_stats.$$
  fi
  if [ -n "$UPLOAD_RSYNC_LOG" ] && [ -f "$UPLOAD_RSYNC_LOG" ]
  then
    # rsync's own log for this upload: the files it sent (itemized as
    # ">f..."), and any errors, without its timestamp prefix
    tail -n +"$((UPLOAD_RSYNC_LOG_LINES + 1))" "$UPLOAD_RSYNC_LOG" 2> /dev/null |
      sed -E 's/^[0-9]{4}\/[0-9]{2}\/[0-9]{2} [0-9:]{8} \[[0-9]+\] //' |
      grep -E '^[<>ch.*]f|rsync|error|warning|vanished|failed' > /tmp/bmwlog_files.$$ || true
    bmwlog_lines upload "  " /tmp/bmwlog_files.$$
    rm -f /tmp/bmwlog_files.$$
  fi
  if [ "$left" -gt 0 ] && [ "$left" -le 20 ]
  then
    local f
    while IFS= read -r f
    do
      if [ -e "$UPLOAD_ROOT/$f" ] || [ -L "$UPLOAD_ROOT/$f" ]
      then
        bmwlog upload "  not uploaded: $f"
      fi
    done < "$UPLOAD_LIST"
  fi
  return 0
}
