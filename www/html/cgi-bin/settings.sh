#!/bin/bash

# Device settings for the web UI's Settings tab (run/dashcam_settings.py).
#   GET  settings.sh                 the options, grouped, with their values
#   POST settings.sh                 save {"values": {KEY: value or null}}
#   GET  settings.sh?wifi-scan       nearby Wi-Fi networks
#   GET  settings.sh?wifi-saved      the board's saved Wi-Fi networks
#   POST settings.sh?wifi-add        {"ssid", "password", "hidden", "connect"}
#   POST settings.sh?wifi-remove     {"id"}
#   GET  settings.sh?network         the board's network software, Wi-Fi chip and access point
#   GET  settings.sh?bt-scan         nearby Bluetooth devices (~10 s)
#   POST settings.sh?bt-pair         {"address", "pin"}
#   POST settings.sh?bt-remove       {"address"}
#   POST settings.sh?apply           {"action": "restart" | "setup" | "update"}
#   POST settings.sh?setup-log       {"cursor"}: setup's output since cursor (none: this run's)
#   GET  settings.sh?version         what setup installed, and where updates come from
#   GET  settings.sh?update-check    compare that with GitHub
# The settings file is root's and on the read-only root filesystem, so the
# helper runs through sudo and remounts as needed.

method=${REQUEST_METHOD:-GET}
action=${QUERY_STRING:-}
case "$action" in
  "")
    if [ "$method" = "POST" ]; then action=set; else action=get; fi
    ;;
  wifi-scan|wifi-saved|network|bt-scan|version|update-check)
    ;;
  wifi-add|wifi-remove|bt-pair|bt-remove|apply|setup-log)
    if [ "$method" != "POST" ]
    then
      printf 'HTTP/1.0 405 Method Not Allowed\r\nContent-type: application/json\r\n\r\n{"error":"use POST"}\n'
      exit 0
    fi
    ;;
  *)
    printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"unknown request"}\n'
    exit 0
    ;;
esac

body=""
if [ "$method" = "POST" ]
then
  # Only the page's own fetch() sends JSON. A form on another site can't
  # (it would need a CORS preflight, which this server doesn't answer), so
  # this stops other sites from changing settings through the browser.
  case "${CONTENT_TYPE:-}" in
    application/json|application/json\;*) ;;
    *)
      printf 'HTTP/1.0 415 Unsupported Media Type\r\nContent-type: application/json\r\n\r\n{"error":"send JSON (Content-Type: application/json)"}\n'
      exit 0
      ;;
  esac
  length=${CONTENT_LENGTH:-0}
  if ! [[ "$length" =~ ^[0-9]+$ ]] || [ "$length" -gt 262144 ]
  then
    printf 'HTTP/1.0 400 Bad Request\r\nContent-type: application/json\r\n\r\n{"error":"bad request body"}\n'
    exit 0
  fi
  body=$(head -c "$length")
fi

if out=$(printf '%s' "$body" | sudo -n /root/bin/dashcam_settings.py web "$action" 2> /dev/null)
then
  status="200 OK"
else
  status="400 Bad Request"
  if [ -z "${out//[[:space:]]/}" ]
  then
    out='{"error":"dashcam_settings.py is not installed or failed"}'
  fi
fi

cat << EOF
HTTP/1.0 $status
Content-type: application/json
Cache-Control: no-store

$out
EOF
