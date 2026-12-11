#!/bin/bash -eu

# Sets up the board's own Wi-Fi access point (AP_SSID, AP_PASS, AP_IP) next to
# its normal Wi-Fi connection, on a second interface (ap0) on the same chip.
# With AP_SSID empty, it removes an access point set up earlier.
#
# How depends on the board's network software, which netcaps.py works out
# (the web UI's Settings › Network shows the same):
#
#   networkmanager     a NetworkManager connection on ap0
#   hostapd-networkd   hostapd on ap0 (dashcam-usb-ap.service), addresses and
#                      DHCP from systemd-networkd: netplan and networkd boards
#   hostapd-dnsmasq    hostapd and dnsmasq through ifupdown: dhcpcd/ifupdown
#                      boards (Raspberry Pi OS Bullseye and earlier)
#
# Anything else (iwd, ConnMan, unrecognized, or a chip that can't run an
# access point while connected) is reported and skipped.
#
# based on https://blog.thewalr.us/2017/09/26/raspberry-pi-zero-w-simultaneous-ap-and-managed-mode-wifi/

function log_progress () {
  if declare -F setup_progress > /dev/null
  then
    setup_progress "configure-ap: $1"
  else
    echo "configure-ap: $1"
  fi
}

readonly AP_UNIT=dashcam-usb-ap.service
readonly AP_UNIT_FILE=/etc/systemd/system/$AP_UNIT
readonly HOSTAPD_CONF=/etc/hostapd/dashcam-usb-ap.conf
readonly AP_NETWORK_FILE=/etc/systemd/network/05-dashcam-usb-ap.network
readonly AP_RUNNER=/root/bin/dashcam-usb-ap
IP=${AP_IP:-"192.168.66.1"}

# --- what kind of board is this ----------------------------------------------

function find_netcaps () {
  local c
  for c in "$(dirname "$0")/netcaps.py" /root/bin/netcaps.py /tmp/netcaps.py
  do
    if [ -r "$c" ]
    then
      echo "$c"
      return 0
    fi
  done
  return 1
}

# Without netcaps.py (or python3): the cases this script always handled.
function fallback_detect () {
  NET_IFACE=$(for n in /sys/class/net/*/wireless; do n=${n%/wireless}; n=${n##*/}; [ "$n" != ap0 ] && echo "$n" && break; done || true)
  NET_AP_REASON=""
  if systemctl --quiet is-active NetworkManager.service
  then
    NET_STACK=networkmanager NET_AP_METHOD=networkmanager
  elif systemctl --quiet is-active systemd-networkd.service
  then
    NET_STACK=networkd NET_AP_METHOD=hostapd-networkd
  elif [ -e /etc/wpa_supplicant/wpa_supplicant.conf ]
  then
    NET_STACK=dhcpcd NET_AP_METHOD=hostapd-dnsmasq
  else
    NET_STACK=unknown NET_AP_METHOD=""
    NET_AP_REASON="the board's network software wasn't recognized"
  fi
  NET_STACK_LABEL=$NET_STACK
}

function detect () {
  local netcaps out
  if netcaps=$(find_netcaps) && command -v python3 > /dev/null && out=$(python3 "$netcaps" --shell)
  then
    eval "$out"
  else
    log_progress "netcaps.py isn't available; using basic detection"
    fallback_detect
  fi
  log_progress "network software: ${NET_STACK_LABEL:-$NET_STACK}; Wi-Fi interface: ${NET_IFACE:-none}"
}

# --- NetworkManager ------------------------------------------------------------

function nm_get_wifi_client_device () {
  for _ in {1..5}
  do
    WLAN="$(nmcli -t -f TYPE,DEVICE c show --active | grep 802-11-wireless | grep -v ":ap0$" | cut -c 17-)"
    if [ -n "$WLAN" ]
    then
      break;
    fi
    log_progress "Waiting for wifi interface to come back up"
    sleep 5
  done

  [ -n "$WLAN" ] && return 0

  # not connected to a network right now: use the interface netcaps found
  if [ -n "${NET_IFACE:-}" ]
  then
    WLAN=$NET_IFACE
    return 0
  fi

  log_progress "Couldn't determine wifi client device"
  nmcli c show
  return 1
}

function nm_add_ap () {
  nm_get_wifi_client_device || return 1

  if ! iw dev ap0 info &> /dev/null
  then
    # create additional virtual interface for the wifi device
    iw dev "$WLAN" interface add ap0 type __ap || return 1
  fi

  # turn off power savings for both interfaces since they use
  # the same underlying hardware, and we don't want one to go
  # into power save mode just because the other is idle
  iw "$WLAN" set power_save off || return 1
  iw ap0 set power_save off || return 1

  # set up access point on the virtual interface using networkmanager
  nmcli con delete DASHCAM_USB_AP &> /dev/null || true
  # the connection's and script's names from before the project was renamed
  nmcli con delete TESLAUSB_AP &> /dev/null || true
  rm -f /etc/network/if-up.d/teslausb-ap
  nmcli con add type wifi ifname ap0 mode ap con-name DASHCAM_USB_AP ssid "$AP_SSID" || return 1
  # don't set band and channel, because that is controlled by the $WLAN interface
  #nmcli con modify DASHCAM_USB_AP 802-11-wireless.band bg
  #nmcli con modify DASHCAM_USB_AP 802-11-wireless.channel 6
  nmcli con modify DASHCAM_USB_AP 802-11-wireless-security.key-mgmt wpa-psk || return 1
  nmcli con modify DASHCAM_USB_AP 802-11-wireless-security.psk "$AP_PASS" || return 1
  nmcli con modify DASHCAM_USB_AP ipv4.addr "$IP/24" || return 1
  nmcli con modify DASHCAM_USB_AP ipv4.method shared || return 1
  nmcli con modify DASHCAM_USB_AP ipv6.method disabled || return 1
  cat > /etc/network/if-up.d/dashcam-usb-ap << EOF
#!/bin/bash

if [ "\$IFACE" = "$WLAN" ]
then
  iw dev $WLAN interface add ap0 type __ap
  iw "$WLAN" set power_save off
  iw ap0 set power_save off
  nmcli con up DASHCAM_USB_AP
fi

EOF
  chmod a+x /etc/network/if-up.d/dashcam-usb-ap || return 1
  # NetworkManager runs if-up.d scripts through its dispatcher
  systemctl enable NetworkManager-dispatcher.service &> /dev/null || true
}

function configure_networkmanager () {
  # force-install iw because otherwise it will get autoremoved when
  # alsa-utils is removed later
  apt-get -y --force-yes install iw
  if ! nm_add_ap
  then
    # Network Manager won't allow adding connections when started with a
    # read-only root fs, even if the root fs is not writeable, so try
    # again after restarting Network Manager
    log_progress "Retrying after restarting Network Manager"
    systemctl restart NetworkManager.service
    if ! nm_add_ap
    then
      log_progress "STOP: Failed to configure AP"
      exit 1
    fi
  fi
  nmcli con up DASHCAM_USB_AP &> /dev/null || log_progress "AP configured, but it didn't come up yet; it starts with the Wi-Fi connection"
  log_progress "AP configured"
}

function remove_networkmanager () {
  if nmcli -t -f NAME c show 2> /dev/null | grep -qx DASHCAM_USB_AP
  then
    nmcli con delete DASHCAM_USB_AP &> /dev/null || true
    log_progress "removed the access point"
  fi
  rm -f /etc/network/if-up.d/dashcam-usb-ap
  iw dev ap0 del &> /dev/null || true
}

# --- hostapd + systemd-networkd (netplan, networkd) -----------------------------

function configure_hostapd_networkd () {
  local wlan=${NET_IFACE:-wlan0} iw_path
  if [ ! -x "$AP_RUNNER" ]
  then
    log_progress "STOP: $AP_RUNNER is missing"
    exit 1
  fi
  log_progress "installing hostapd and iw"
  apt-get -y install hostapd iw
  # Debian's hostapd.service reads /etc/hostapd/hostapd.conf; this access
  # point has its own unit
  systemctl disable --now hostapd.service &> /dev/null || true
  iw_path=$(command -v iw)

  log_progress "configuring AP '$AP_SSID' on ap0 (Wi-Fi interface $wlan) with IP $IP"
  mkdir -p /etc/hostapd
  (
    umask 077
    cat > "$HOSTAPD_CONF" <<- EOF
	# Dashcam USB access point, written by setup (configure-ap.sh).
	# dashcam-usb-ap adds the interface and channel when it starts hostapd.
	ctrl_interface=/run/hostapd
	ctrl_interface_group=0
	driver=nl80211
	ssid=${AP_SSID}
	utf8_ssid=1
	auth_algs=1
	macaddr_acl=0
	ignore_broadcast_ssid=0
	wpa=2
	wpa_passphrase=${AP_PASS}
	wpa_key_mgmt=WPA-PSK
	rsn_pairwise=CCMP
	EOF
  )

  cat > "$AP_UNIT_FILE" <<- EOF
	[Unit]
	Description=Dashcam USB Wi-Fi access point (hostapd on ap0)
	BindsTo=sys-subsystem-net-devices-${wlan}.device
	After=sys-subsystem-net-devices-${wlan}.device systemd-networkd.service
	StartLimitIntervalSec=0

	[Service]
	Type=forking
	PIDFile=/run/dashcam-usb-ap/hostapd.pid
	EnvironmentFile=-/etc/default/dashcam-usb-ap
	ExecStart=${AP_RUNNER} start ${wlan}
	ExecStopPost=-${iw_path} dev ap0 del
	Restart=on-failure
	RestartSec=15

	[Install]
	WantedBy=multi-user.target
	EOF

  # networkd gives ap0 its address and hands out the rest of the /24 (from
  # .10), without a default route: clients keep using their mobile data.
  # PersistLeases=no: from systemd 256 the DHCP server doesn't start until it
  # can save leases in /var/lib/systemd/network, which the read-only root
  # never allows. Older networkd ignores the setting with a warning.
  mkdir -p /etc/systemd/network
  cat > "$AP_NETWORK_FILE" <<- EOF
	# Dashcam USB access point, written by setup (configure-ap.sh)
	[Match]
	Name=ap0

	[Link]
	RequiredForOnline=no

	[Network]
	Address=${IP}/24
	DHCPServer=yes
	ConfigureWithoutCarrier=yes
	LinkLocalAddressing=no
	IPv6AcceptRA=no

	[DHCPServer]
	PoolOffset=10
	PoolSize=245
	EmitRouter=no
	EmitDNS=no
	PersistLeases=no
	EOF

  systemctl daemon-reload
  systemctl enable "$AP_UNIT"
  networkctl reload &> /dev/null || systemctl restart systemd-networkd.service
  if systemctl restart "$AP_UNIT"
  then
    log_progress "AP configured and running"
  else
    log_progress "WARNING: AP configured, but it didn't start; see 'journalctl -u $AP_UNIT'"
  fi
}

function remove_hostapd_networkd () {
  if [ -e "$AP_UNIT_FILE" ] || [ -e "$AP_NETWORK_FILE" ]
  then
    systemctl disable --now "$AP_UNIT" &> /dev/null || true
    rm -f "$AP_UNIT_FILE" "$AP_NETWORK_FILE" "$HOSTAPD_CONF"
    systemctl daemon-reload
    networkctl reload &> /dev/null || true
    log_progress "removed the access point"
  fi
}

# --- hostapd + dnsmasq through ifupdown (dhcpcd, ifupdown) ----------------------

function configure_hostapd_dnsmasq () {
  if [ ! -e /etc/wpa_supplicant/wpa_supplicant.conf ]
  then
    log_progress "WARNING: no /etc/wpa_supplicant/wpa_supplicant.conf, can't set up the access point"
    exit 0
  fi

  if grep -q id_str /etc/wpa_supplicant/wpa_supplicant.conf
  then
    log_progress "AP mode already configured"
    exit 0
  fi

  NET=$(echo -n "$IP" | sed -e 's/\.[0-9]\{1,3\}$//')
  WLAN=${NET_IFACE:-wlan0}

  # install required packages
  log_progress "installing dnsmasq and hostapd"
  apt-get -y --force-yes install dnsmasq hostapd

  log_progress "configuring AP '$AP_SSID' with IP $IP"
  # create udev rule
  MAC="$(cat "/sys/class/net/$WLAN/address")"
  PHY="$(cat "/sys/class/net/$WLAN/phy80211/name" 2> /dev/null || echo phy0)"
  cat <<- EOF > /etc/udev/rules.d/70-persistent-net.rules
	SUBSYSTEM=="ieee80211", ACTION=="add|change", ATTR{macaddress}=="$MAC", KERNEL=="$PHY", \
	RUN+="/sbin/iw phy $PHY interface add ap0 type __ap", \
	RUN+="/bin/ip link set ap0 address $MAC"
	EOF

  # configure dnsmasq
  cat <<- EOF > /etc/dnsmasq.conf
	interface=lo,ap0
	no-dhcp-interface=lo,$WLAN
	bind-interfaces
	bogus-priv
	dhcp-range=${NET}.10,${NET}.254,12h
	# don't configure a default route, we're not a router
	dhcp-option=3
	EOF

  # configure hostapd
  cat <<- EOF > /etc/hostapd/hostapd.conf
	ctrl_interface=/var/run/hostapd
	ctrl_interface_group=0
	interface=ap0
	driver=nl80211
	ssid=${AP_SSID}
	hw_mode=g
	channel=11
	wmm_enabled=0
	macaddr_acl=0
	auth_algs=1
	wpa=2
	wpa_passphrase=${AP_PASS}
	wpa_key_mgmt=WPA-PSK
	wpa_pairwise=TKIP CCMP
	rsn_pairwise=CCMP
	EOF
  cat <<- EOF > /etc/default/hostapd
	DAEMON_CONF="/etc/hostapd/hostapd.conf"
	EOF

  # define network interfaces. Note use of 'AP1' name, defined in wpa_supplication.conf below
  cat <<- EOF > /etc/network/interfaces
	source-directory /etc/network/interfaces.d

	auto lo
	auto ap0
	auto $WLAN
	iface lo inet loopback

	allow-hotplug ap0
	iface ap0 inet static
	    address ${IP}
	    netmask 255.255.255.0
	    hostapd /etc/hostapd/hostapd.conf

	allow-hotplug $WLAN
	iface $WLAN inet manual
	    wpa-roam /etc/wpa_supplicant/wpa_supplicant.conf
	iface AP1 inet dhcp
	EOF

  # For bullseye it is apparently necessary to explicitly disable wpa_supplicant for the ap0 interface
  cat <<- EOF >> /etc/dhcpcd.conf
	# disable wpa_supplicant for the ap0 interface
	interface ap0
	nohook wpa_supplicant
	EOF

  if [ ! -L /var/lib/misc ]
  then
    if ! findmnt --mountpoint /mutable
    then
        mount /mutable
    fi
    mkdir -p /mutable/varlib
    mv /var/lib/misc /mutable/varlib
    ln -s /mutable/varlib/misc /var/lib/misc
  fi

  # update the host name to have the AP IP address, otherwise
  # clients connected to the IP will get 127.0.0.1 when looking
  # up the board's host name
  sed -i -e "/^127.0.0.1\s*localhost/b; s/^127.0.0.1\(\s*.*\)/$IP\1/" /etc/hosts

  # add ID string to wpa_supplicant (the web UI adds it to networks it saves too)
  sed -i -e 's/}/  id_str="AP1"\n}/'  /etc/wpa_supplicant/wpa_supplicant.conf
  log_progress "AP configured"
}

# --- main ------------------------------------------------------------------------

detect

if [ -z "${AP_SSID:-}" ]
then
  # no access point wanted: take down one set up earlier
  case "${NET_AP_METHOD:-}" in
    networkmanager) remove_networkmanager ;;
    hostapd-networkd) remove_hostapd_networkd ;;
  esac
  exit 0
fi

if [ -z "${AP_PASS+x}" ] || [ "$AP_PASS" = "password" ] || (( ${#AP_PASS} < 8))
then
  log_progress "AP_PASS not set, not changed from default, or too short"
  exit 1
fi

case "${NET_AP_METHOD:-}" in
  networkmanager)
    configure_networkmanager
    ;;
  hostapd-networkd)
    configure_hostapd_networkd
    ;;
  hostapd-dnsmasq)
    configure_hostapd_dnsmasq
    ;;
  *)
    log_progress "WARNING: can't set up the access point here: ${NET_AP_REASON:-unknown reason}"
    ;;
esac
exit 0
