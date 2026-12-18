#!/bin/bash

# OBD-II telemetry settings and status for the web UI (see doc/Telemetry.md).
#   GET  obd.sh            settings, status and the fields that can be recorded
#   POST obd.sh            save settings (JSON body); answers like GET
#   GET  obd.sh?scan       nearby Bluetooth devices (takes ~10 s)
#   POST obd.sh?pair       pair with a dongle ({"address": ..., "pin": ...})
#   POST obd.sh?forget     forget a dongle's pairing ({"address": ...}, default
#                          the configured dongle)
#   GET  obd.sh?diag       the latest failed-pairing report
#   GET  obd.sh?probe      that, plus a fresh report on the Bluetooth setup (a few s)
#   GET  obd.sh?since=EPOCH            the OBD tab's live chart samples
#   GET  obd.sh?minutes=N[&points=P]   its history, averaged to at most P points
# /root/bin isn't readable by www-data, so bmwobd.py runs through sudo.

action=get
query=""
case "${QUERY_STRING:-}" in
  scan) action=scan ;;
  pair) action=pair ;;
  forget) action=forget ;;
  diag) action=diag ;;
  probe) action=probe ;;
  since=*|minutes=*)
    query=$QUERY_STRING
    if ! [[ "$query" =~ ^[a-z0-9=\&.]*$ ]]
    then
      printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"bad request"}\n'
      exit 0
    fi
    action=chart
    ;;
  "") ;;
  *)
    printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"unknown request"}\n'
    exit 0
    ;;
esac
if [ "${REQUEST_METHOD:-GET}" = "POST" ] && [ "$action" = "get" ]
then
  action=set
fi

body=""
if [ "$action" = "set" ] || [ "$action" = "pair" ] || [ "$action" = "forget" ]
then
  length=${CONTENT_LENGTH:-0}
  if ! [[ "$length" =~ ^[0-9]+$ ]] || [ "$length" -gt 65536 ]
  then
    printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"bad request body"}\n'
    exit 0
  fi
  body=$(head -c "$length")
fi

if out=$(printf '%s' "$body" | sudo -n /root/bin/bmwobd.py web "$action" --query "$query" 2> /dev/null)
then
  status="200 OK"
else
  status="400 Bad Request"
  if [ -z "$out" ]
  then
    out='{"error":"bmwobd.py is not installed or failed"}'
  fi
fi

cat << EOF
HTTP/1.0 $status
Content-type: application/json
Cache-Control: no-store

$out
EOF
