#!/bin/bash
# shellcheck disable=SC2016
# SC2016 shellcheck wants double quotes for the free/used space calculation
# below, but that requires additional ugly escaping

json_escape() {
  local s="${1:-}"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/ }"
  s="${s//$'\r'/}"
  printf '%s' "$s"
}

if [[ -e /sys/kernel/config/usb_gadget/teslausb ]]
then
  drives_active=yes
else
  drives_active=no
fi

readarray -t snapshots < <(find /backingfiles/snapshots/ -name snap.bin 2> /dev/null | sort)
readonly numsnapshots=${#snapshots[@]}
oldestsnapshot=""
newestsnapshot=""
if [[ "$numsnapshots" != "0" ]]
then
  oldestsnapshot=$(stat --format="%Y" "${snapshots[0]}" 2>/dev/null || true)
  newestsnapshot=$(stat --format="%Y" "${snapshots[-1]}" 2>/dev/null || true)
fi

wifidev=$(find /sys/class/net/ -type l -name 'wl*' -printf '%P' -quit 2>/dev/null || true)

if [ -n "$wifidev" ]
then
  wifi_ssid=$(iwgetid -r "$wifidev" 2>/dev/null || true)
  wifi_freq=$(iwgetid -r -f "$wifidev" 2>/dev/null || true)
  wifi_strength=$(iwconfig "$wifidev" 2>/dev/null | grep "Link Quality" | sed 's/ *Link Quality=\([0-9]*\)\/\([0-9]*\)\(.*\)/\1\/\2/' || true)
  read -r _ wifi_ip _ < <(ifconfig "$wifidev" 2>/dev/null | grep "inet " || true)
else
  wifi_ssid=
  wifi_freq=
  wifi_strength=
  wifi_ip=
fi

ethdev=$(find /sys/class/net/ -type l \( -name 'eth*' -o -name 'en*' \) -printf '%P' -quit 2>/dev/null || true)

if [ -n "$ethdev" ]
then
  read -r _ ether_ip _ < <(ifconfig "$ethdev" 2>/dev/null | grep "inet " || true)
  IFS=" :" read -r _ ether_speed < <(ethtool "$ethdev" 2>&1 | grep Speed || true)
else
  ether_ip=
  ether_speed=
fi

read -r -d ' ' ut < /proc/uptime || ut=0

cpu_temp=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || true)
fan_speed=$(cat /sys/devices/platform/cooling_fan/hwmon/*/fan1_input 2>/dev/null || echo "N/A")

external_5v=$(sudo -n vcgencmd pmic_read_adc EXT5V_V 2>/dev/null) && external_5v=${external_5v##*=} && external_5v=${external_5v%V} || external_5v="N/A"
rtc_batt_v=$(sudo -n vcgencmd pmic_read_adc BATT_V 2>/dev/null) && rtc_batt_v=${rtc_batt_v##*=} && rtc_batt_v=${rtc_batt_v%V} || rtc_batt_v="N/A"
throttled=$(sudo -n vcgencmd get_throttled 2>/dev/null | sed -n 's/^throttled=//p' || echo "N/A")

device_model=""
if [ -r /sys/firmware/devicetree/base/model ]
then
  device_model=$(tr -d '\0' < /sys/firmware/devicetree/base/model 2>/dev/null || true)
elif [ -r /proc/device-tree/model ]
then
  device_model=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)
fi
if [ -z "$device_model" ]
then
  device_model=$(uname -m 2>/dev/null || echo "Linux")
fi
host_name=$(hostname 2>/dev/null || true)

if pgrep -f bmw_probe.py >/dev/null 2>&1
then
  bmw_probe_active=yes
else
  bmw_probe_active=no
fi

if [ -e /tmp/archive_is_unreachable ] || pgrep -f archive-clips.sh >/dev/null 2>&1
then
  archiving_active=yes
else
  archiving_active=no
fi

cat << EOF
HTTP/1.0 200 OK
Content-type: application/json

{
   "device_model": "$(json_escape "$device_model")",
   "hostname": "$(json_escape "$host_name")",
   "cpu_temp": "$(json_escape "$cpu_temp")",
   "fan_speed": "$(json_escape "$fan_speed")",
   "external_5v": "$(json_escape "$external_5v")",
   "throttled": "$(json_escape "$throttled")",
   "rtc_batt_v": "$(json_escape "$rtc_batt_v")",
   "num_snapshots": "$numsnapshots",
   "snapshot_oldest": "$oldestsnapshot",
   "snapshot_newest": "$newestsnapshot",
   $(eval "$(stat --file-system --format='echo -e \"total_space\": \"$((%b*%S))\",\\\n\ \ \ \"free_space\": \"$((%f*%S))\",' /backingfiles/. 2>/dev/null || echo 'echo -e \"total_space\": \"0\",\\\n\ \ \ \"free_space\": \"0\",')")
   "uptime": "$ut",
   "drives_active": "$drives_active",
   "archiving_active": "$archiving_active",
   "bmw_probe_active": "$bmw_probe_active",
   "wifi_ssid": "$(json_escape "$wifi_ssid")",
   "wifi_freq": "$(json_escape "$wifi_freq")",
   "wifi_strength": "$(json_escape "$wifi_strength")",
   "wifi_ip": "$(json_escape "$wifi_ip")",
   "ether_ip": "$(json_escape "$ether_ip")",
   "ether_speed": "$(json_escape "$ether_speed")"
}
EOF
