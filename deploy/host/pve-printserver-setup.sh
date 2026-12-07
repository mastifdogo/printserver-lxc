#!/bin/sh
# Run on the Proxmox host (the node's shell), not inside the container:
#
#   sh pve-printserver-setup.sh <ctid> [usb-vendor-id ...]
#
# It gives container <ctid> what a template cannot carry:
#   - the host's USB devices (/dev/bus/usb), so CUPS and SANE see the printer
#   - /dev/net/tun, so Tailscale can run
# and tells the host to make USB printers usable by an unprivileged
# container (a udev rule that sets mode 0666 on them). A scanner that is not
# also a printer needs its vendor id (the first half of "ID 04a9:190d" in
# lsusb) as an extra argument.
#
# Safe to run again. Restart the container afterwards: pct reboot <ctid>
set -eu

ctid=${1:-}
case "$ctid" in '' | *[!0-9]*) echo "usage: $0 <ctid> [usb-vendor-id ...]" >&2; exit 1 ;; esac
shift
conf=/etc/pve/lxc/$ctid.conf
[ -f "$conf" ] || { echo "no container $ctid on this node ($conf not found)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

# A Proxmox "Device Passthrough" entry for the same devices makes the
# container fail to start ("Failed to run autodev hooks"): Proxmox then
# tries to create a device that the lines below already pass in.
clash=$(grep -E '^dev[0-9]+:[[:space:]]*/dev/(bus/usb|net/tun)' "$conf" | cut -d: -f1 || true)
if [ -n "$clash" ]; then
	echo "Container $ctid already has device passthrough entries for USB or /dev/net/tun:" >&2
	grep -E '^dev[0-9]+:[[:space:]]*/dev/(bus/usb|net/tun)' "$conf" | sed 's/^/  /' >&2
	echo "This script passes in every USB device and /dev/net/tun itself, and the two" >&2
	echo "together stop the container from starting. Remove them, then run this again:" >&2
	for d in $clash; do echo "  pct set $ctid --delete $d" >&2; done
	exit 1
fi

add() {
	if grep -qxF "$1" "$conf"; then echo "  already there: $1"; else echo "$1" >>"$conf"; echo "  added: $1"; fi
}
# A snapshot section ([name]) would swallow lines appended to the file.
if grep -q '^\[' "$conf"; then
	echo "container $ctid has snapshots, so its config can't be appended to safely." >&2
	echo "Add these lines by hand above the first [snapshot] line of $conf:" >&2
	add() { echo "  $1" >&2; }
fi
echo "Container $ctid:"
add "lxc.cgroup2.devices.allow: c 189:* rwm"
add "lxc.mount.entry: /dev/bus/usb dev/bus/usb none bind,optional,create=dir"
add "lxc.cgroup2.devices.allow: c 10:200 rwm"
add "lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file"

rules=/etc/udev/rules.d/99-printserver-usb.rules
{
	echo "# Written by pve-printserver-setup.sh: lets an unprivileged container use USB printers and scanners."
	echo '# Any device with a printer interface (class 07), which covers printer/scanner combinations:'
	echo 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ENV{ID_USB_INTERFACES}=="*:0701*", MODE="0666"'
	echo '# The Raven Compact scanner (Avision 0638:3200): open it to the container, and release it from'
	echo '# the kernel printer driver, which claims it and stops the scanner software from opening it:'
	echo 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0638", ATTR{idProduct}=="3200", MODE="0666"'
	echo 'ACTION=="bind", SUBSYSTEM=="usb", DRIVER=="usblp", ATTRS{idVendor}=="0638", ATTRS{idProduct}=="3200", RUN+="/bin/sh -c '"'"'echo -n %k > /sys/bus/usb/drivers/usblp/unbind'"'"'"'
	[ -f "$rules" ] && grep '^SUBSYSTEM.*ATTR{idVendor}=="[0-9a-f]*", MODE' "$rules" || true
	for v in "$@"; do
		case "$v" in
		[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F])
			echo "SUBSYSTEM==\"usb\", ENV{DEVTYPE}==\"usb_device\", ATTR{idVendor}==\"$(echo "$v" | tr 'A-F' 'a-f')\", MODE=\"0666\""
			;;
		*) echo "ignoring '$v': a vendor id is four hex digits, e.g. 04a9" >&2 ;;
		esac
	done
} | awk '!seen[$0]++' >"$rules.new"
mv "$rules.new" "$rules"
udevadm control --reload
udevadm trigger --subsystem-match=usb --action=change
echo "Host: wrote $rules"
echo
echo "Now:  pct reboot $ctid    then inside it:  printserver-status"
