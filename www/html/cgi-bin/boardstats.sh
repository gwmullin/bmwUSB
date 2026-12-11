#!/bin/bash

# Board health (CPU, temperatures, encoder, disks, ...) for the web UI's
# Board tab; recorded by boardstats.py (see doc/BoardStats.md).
#   GET boardstats.sh?since=EPOCH            live samples newer than EPOCH
#   GET boardstats.sh?minutes=N[&points=P]   history, averaged to at most P points
# /root/bin isn't readable by www-data, so boardstats.py runs through sudo.

query=${QUERY_STRING:-}
if ! [[ "$query" =~ ^[a-z0-9=\&.]*$ ]]
then
  printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"bad request"}\n'
  exit 0
fi

if out=$(sudo -n /root/bin/boardstats.py web "$query" 2> /dev/null)
then
  status="200 OK"
else
  status="400 Bad Request"
  if [ -z "$out" ]
  then
    out='{"error":"boardstats.py is not installed or failed"}'
  fi
fi

cat << EOT
HTTP/1.0 $status
Content-type: application/json
Cache-Control: no-store

$out
EOT
