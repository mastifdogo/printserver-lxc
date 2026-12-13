#!/usr/bin/env bash
# Tries a template's first boot without a Proxmox host: unpacks it, runs the
# first-boot script inside it (twice: the second run must do nothing), checks
# what that made, then starts the admin page there and signs in with the
# generated password, which must then be replaced. Not a booted container.
#
#   sudo deploy/lxc-template/test-firstboot.sh <template.tar.zst> <version> [--drivers]
#
# --drivers: also check the Raven Compact driver and the patched AirSane that a
# release carries (CI builds the template without them).
set -euo pipefail

tpl=${1:?usage: $0 <template.tar.zst> <version> [--drivers]}
version=${2:?usage: $0 <template.tar.zst> <version> [--drivers]}
drivers=${3:-}
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

rootfs=$(mktemp -d)
admin_pid=""
cleanup() {
	[ -n "$admin_pid" ] && kill "$admin_pid" 2>/dev/null || true
	umount "$rootfs/proc" "$rootfs/dev" 2>/dev/null || true
	rm -rf "$rootfs"
}
trap cleanup EXIT
tar --zstd -xpf "$tpl" -C "$rootfs"
mkdir -p "$rootfs/dev" "$rootfs/proc"
mount --bind /dev "$rootfs/dev"
mount -t proc proc "$rootfs/proc"

chroot "$rootfs" /usr/local/sbin/printserver-firstboot
chroot "$rootfs" /usr/local/sbin/printserver-firstboot | grep -q 'already provisioned'
chroot "$rootfs" sh -euc '
	id admin | grep -q lpadmin
	[ "$(stat -c %a /root/printserver-admin-password)" = 600 ]
	[ "$(stat -c %a /etc/printserver/admin.hash)" = 600 ]
	[ -e /etc/printserver/must-change-password ]
	[ -s /etc/ssh/ssh_host_ed25519_key ]
	grep -q "Admin page: https" /etc/motd && grep -q "/root/printserver-admin-password" /etc/motd
	grep -q "https://\\\\4/" /etc/issue
	[ -e /var/lib/printserver/update-config/run-now ]   # first boot asks for the newest release
	[ "$(cat /etc/printserver/update-repo)" = mastifdogo/printserver-lxc ]
	cupsd -t
	! ldd /usr/local/bin/airsaned | grep "not found"
	grep -q "= all" /etc/ipp-usb/ipp-usb.conf
	for u in printserver-firstboot printserver-admin printserver-update.timer printserver-update.path printserver-backup.timer printserver-backup.path cups avahi-daemon airsaned ipp-usb-standalone tailscaled ssh; do
		printf "%s: " "$u"; systemctl is-enabled "$u"
	done
	! systemctl is-enabled printserver-update-check.timer 2>/dev/null
	[ "$(cat /usr/local/share/printserver/version)" = "$0" ]
	grep -qa "image height was unknown" /usr/local/bin/airsaned
	python3 /usr/local/lib/printserver/raven/make-flatfield.py --help >/dev/null
	dpkg-query -W cups tailscale ipp-usb sane-airscan python3
' "$version"
if [ "$drivers" = --drivers ]; then
	chroot "$rootfs" sh -euc '
		cat /usr/local/share/printserver/raven-backend /usr/local/share/printserver/airsane
		# Only the rebuilt avision backend, as the calibration uses it. (All backends
		# together need the D-Bus daemon, which an unpacked image does not run.)
		SANE_CONFIG_DIR=/usr/local/share/printserver/raven-sane.d scanimage -L
	'
fi
rm -f "$rootfs/var/lib/printserver/update-config/run-now"

# The admin page, over HTTPS with the certificate first boot made.
chroot "$rootfs" env PRINTSERVER_HTTPS_PORT=8443 PRINTSERVER_HTTP_PORT=8480 /usr/local/sbin/printserver-admin serve &
admin_pid=$!
for _ in $(seq 1 20); do curl -ksf -o /dev/null https://localhost:8443/health && break; sleep 1; done
jar=$(mktemp)
pw=$(cat "$rootfs/root/printserver-admin-password")
code() { curl -ks -o /dev/null -w "%{http_code}" "$@"; }
post() { curl -ks -b "$jar" -c "$jar" -H "Content-Type: application/json" "$@"; }
curl -ksf https://localhost:8443/health | grep -q "\"version\": \"$version\""
curl -ksf https://localhost:8443/ | grep -q "<title>Print server</title>"
for f in app.js app.css theme.js shell.js printserver.css; do curl -ksf -o /dev/null "https://localhost:8443/$f"; done
[ "$(code https://localhost:8443/api/state)" = 401 ]
[ "$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" http://localhost:8480/)" = "301 https://localhost:8443/" ]
[ "$(post -o /dev/null -w "%{http_code}" -d '{"password":"wrong"}' https://localhost:8443/api/login)" = 401 ]
# The generated password signs in, but the page does nothing until it is replaced.
post -f -d "{\"password\":\"$pw\"}" https://localhost:8443/api/login | grep -q '"must_change": true'
[ "$(code -b "$jar" https://localhost:8443/api/state)" = 403 ]
# 4 characters are enough, for CUPS's login (chpasswd) too: the page answers 400 if that failed.
post -f -d "{\"current\":\"$pw\",\"new\":\"abcd\"}" https://localhost:8443/api/password >/dev/null
[ ! -e "$rootfs/etc/printserver/must-change-password" ]
[ ! -e "$rootfs/root/printserver-admin-password" ]
curl -ksf -b "$jar" https://localhost:8443/api/state | tee "$rootfs/tmp/state.json" | python3 -m json.tool >/dev/null
python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); assert s["update"]["installed"]==sys.argv[2] and s["password_file"] is False, s' \
	"$rootfs/tmp/state.json" "$version"
# "Check now" only asks: it writes the request file the .path unit watches.
post -f -d '{}' https://localhost:8443/api/update/run >/dev/null
[ -e "$rootfs/var/lib/printserver/update-config/run-now" ]
post -f -d '{"on": true}' https://localhost:8443/api/update/auto >/dev/null
[ "$(cat "$rootfs/var/lib/printserver/update-config/auto")" = on ]
echo "first boot and the admin page work in $tpl"
