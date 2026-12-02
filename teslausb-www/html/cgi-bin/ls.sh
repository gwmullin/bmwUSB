#!/bin/bash

# shellcheck source=.path_helper
source "$(dirname "$0")/.path_helper"

decode_query_args
root_dir="$(resolve_allowed_root "${urlargs[0]:-}" ro)" || {
  send_bad_request "Invalid path"
  exit 0
}

cd -- "$root_dir" || {
  send_bad_request "Invalid path"
  exit 0
}

raw_lspath="${urlargs[1]:-.}"
if (( ${#urlargs[@]} > 2 )); then
  raw_lspath="${urlargs[*]:1}"
fi
lspath="$(resolve_child_path "$root_dir" "$raw_lspath")" || {
  send_bad_request "Invalid path"
  exit 0
}

find_target="."
if [[ "$lspath" != "." ]]; then
  find_target="./${lspath#./}"
fi

cat << EOF
HTTP/1.0 200 OK
Content-type: text/plain

EOF
{
  find "$find_target" -mindepth 1 -maxdepth 1 \( -type d -printf 'd:%p\n' \) -o -printf "f:%p:%s\n"
  find "$find_target" -mindepth 2 -maxdepth 2 \( -type d -printf 'D:%p\n' -prune \)
  eval "$(stat --file-system --format="echo s:\$((%f*%S)):\$((%b*%S))" -- "$find_target")"
} | sed 's/:\.\//:/' | LC_ALL=C sort -f
