#!/bin/bash

# shellcheck source=.path_helper
source "$(dirname "$0")/.path_helper"

decode_query_args
dir="$(resolve_allowed_root "${urlargs[0]:-}" ro)" || {
  send_bad_request "Bad request"
  exit 0
}

rel="$(resolve_child_path "$dir" "${urlargs[1]:-}")" || {
  send_bad_request "Bad request"
  exit 0
}

file="$dir/$rel"
if [[ "${#urlargs[@]}" == 2 && -d "$dir" && -f "$file" ]]
then
  str=$(file -b --mime-type -- "$file")
  filename="${file##*/}"
  filename="${filename//\"/}"
  echo "HTTP/1.0 200 OK"
  echo "Content-type: $str"
  echo "Content-Disposition: attachment; filename=\"$filename\""
  echo
  cat -- "$file"
else
  echo "HTTP/1.0 400 Bad Request"
  echo "Content-type: text/plain"
  echo
  echo "Bad request"
fi
