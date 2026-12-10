#!/bin/bash

# shellcheck source=.path_helper
source "$(dirname "$0")/.path_helper"

decode_query_args
root_dir="$(resolve_allowed_root "${urlargs[0]:-}" rw)" || {
  send_bad_request "FAILED"
  exit 0
}

cd -- "$root_dir" || {
  send_bad_request "FAILED"
  exit 0
}

destpath="$(resolve_child_path "$root_dir" "${urlargs[1]:-}")" || {
  send_bad_request "FAILED"
  exit 0
}
if [[ -z "$destpath" || "$destpath" == "." ]]; then
  send_bad_request "FAILED"
  exit 0
fi

destdir="${destpath%/*}"
if [ "$destdir" = "$destpath" ]
then
  destdir=.
fi

if [ "${REQUEST_METHOD:-}" = "POST" ]
then
  if [ "${CONTENT_LENGTH:-0}" -gt 0 ]
  then
    if mkdir -p -- "$destdir" && cat > "$destpath"
    then
      cat << EOF
HTTP/1.0 200 OK
Content-type: text/plain

EOF
      exit 0
    fi
  fi
fi

cat << EOF
HTTP/1.0 413 Payload Too Large
Content-type: text/plain

EOF
