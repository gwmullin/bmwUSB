#!/bin/bash

tmpfile="/tmp/randomdata$$"
trap 'rm -f -- "$tmpfile"' EXIT

cat << EOF
HTTP/1.0 200 OK
Content-type: application/octet-stream

EOF

dd if=/dev/urandom of="$tmpfile" bs=1M count=1 2>/dev/null
while cat -- "$tmpfile"
do
  true
done
