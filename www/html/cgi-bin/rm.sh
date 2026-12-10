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

declare -a safe_args=()
for arg in "${urlargs[@]:1}"; do
  safe="$(resolve_child_path "$root_dir" "$arg")" || {
    send_bad_request "FAILED"
    exit 0
  }
  if [[ "$safe" == "." ]]; then
    send_bad_request "FAILED"
    exit 0
  fi
  safe_args+=("$safe")
done

if (( ${#safe_args[@]} == 0 )); then
  send_bad_request "FAILED"
  exit 0
fi

cat << EOF
HTTP/1.0 200 OK
Content-type: text/plain

EOF
if rm -r -- "${safe_args[@]}" &> /dev/null
then
  echo OK
else
  echo FAILED
fi
