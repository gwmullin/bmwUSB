#!/bin/bash

# shellcheck source=.path_helper
source "$(dirname "$0")/.path_helper"

decode_query_args
root_dir="$(resolve_allowed_root "${urlargs[0]:-}" ro)" || {
  send_bad_request "Bad request"
  exit 0
}

cd -- "$root_dir" || {
  send_bad_request "Bad request"
  exit 0
}

declare -a safe_args=()
for arg in "${urlargs[@]:1}"; do
  safe="$(resolve_child_path "$root_dir" "$arg")" || {
    send_bad_request "Bad request"
    exit 0
  }
  safe_args+=("$safe")
done

if (( ${#safe_args[@]} == 0 )); then
  send_bad_request "Bad request"
  exit 0
fi

echo "HTTP/1.0 200 OK"
echo "Content-type: application/zip"
echo
for i in "${safe_args[@]}"
do
  echo "$i"
done | zip -r -0 - -@ 2> /tmp/zipout.txt
