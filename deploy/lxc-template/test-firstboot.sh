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
caddy_log=$(mktemp)
# Which check failed, and what Caddy said: most checks here print nothing themselves.
trap 'echo "test-firstboot: line $LINENO failed: $BASH_COMMAND" >&2; tail -n 20 "$caddy_log" >&2' ERR
cleanup() {
	[ -n "$admin_pid" ] && kill "$admin_pid" 2>/dev/null || true
	umount "$rootfs/proc" "$rootfs/dev" 2>/dev/null || true
	rm -rf "$rootfs" "$caddy_log"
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
	own=/var/lib/printserver/admin
	[ "$(stat -c "%a %u:%g" $own)" = "700 990:990" ]
	for f in initial-password admin.hash must-change-password; do [ "$(stat -c "%a %u:%g" $own/$f)" = "600 990:990" ]; done
	[ ! -e /root/printserver-admin-password ] && [ ! -e /etc/printserver/admin.hash ]
	[ -s /etc/ssh/ssh_host_ed25519_key ]
	mkdir -p /run/sshd && sshd -T | grep -qx "denyusers admin"   # the CUPS login does not open SSH
	grep -q "Admin page: https" /etc/motd && grep -q "$own/initial-password" /etc/motd
	grep -q "https://\\\\4/" /etc/issue
	! ls /etc/systemd/system/printserver-update* 2>/dev/null   # nothing in here can start an update
	[ "$(cat /etc/printserver/update-repo)" = mastifdogo/printserver-lxc ]
	cupsd -t
	! ldd /usr/local/bin/airsaned | grep "not found"
	grep -q "= all" /etc/ipp-usb/ipp-usb.conf
	for u in printserver-firstboot printserver-admin printserver-restart@cups.path printserver-restart@avahi-daemon.path printserver-restart@airsaned.path printserver-restart@ipp-usb-standalone.path printserver-backup.timer printserver-backup.path cups avahi-daemon airsaned ipp-usb-standalone tailscaled ssh; do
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

# HTTPS as a container has it: first boot made this container's certificate
# authority and Caddy's configuration (and none of it was in the image).
chroot "$rootfs" sh -euc '
	[ -s /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt ]
	[ "$(stat -c %U /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.key)" = caddy ]
	grep -q "^PRINTSERVER_ADDR=127.0.0.1:8080$" /etc/printserver/printserver.env
	grep -q "^TLS_NAMES=." /etc/printserver/printserver.env
	cmp /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt /etc/caddy/printserver/root.crt
	grep -q "$(printserver-tls fingerprint)" /etc/motd
	grep -q "http://\\\\4/ca.crt" /etc/issue
'
name=$(chroot "$rootfs" printserver-tls names | head -n1)
# The admin page behind Caddy, as the units start them (Caddy as root here: an
# unpacked image has no systemd to give the caddy user its port capability).
chroot "$rootfs" setpriv --reuid=990 --regid=990 --clear-groups --no-new-privs env HOME=/var/lib/printserver/admin PRINTSERVER_ADDR=127.0.0.1:8080 /usr/local/sbin/printserver-admin serve &
admin_pid=$!
mkdir -p "$rootfs/run/caddy-printserver" # the unit's RuntimeDirectory=
chroot "$rootfs" env HOME=/var/lib/caddy caddy run --config /etc/caddy/printserver/Caddyfile >"$caddy_log" 2>&1 &
caddy_pid=$!
trap 'kill "$caddy_pid" 2>/dev/null || true; cleanup' EXIT
cp "$rootfs/etc/caddy/printserver/root.crt" "$rootfs/tmp/root.crt"
base=https://$name
curl() { command curl --noproxy '*' --resolve "$name:443:127.0.0.1" --resolve "$name:80:127.0.0.1" --cacert "$rootfs/tmp/root.crt" "$@"; }
up=""
for _ in $(seq 1 30); do curl -sf -o /dev/null "$base/health" && { up=yes; break; }; sleep 1; done
[ -n "$up" ] || { echo "test-firstboot: $base/health did not answer in 30 seconds:" >&2; curl -sS -o /dev/null "$base/health" || true; kill -0 "$caddy_pid" || true; false; }
# Port 80: the root certificate, and a redirect for everything else.
[ "$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" "http://$name/x")" = "308 $base/x" ]
curl -sf "http://$name/ca.crt" | cmp - "$rootfs/tmp/root.crt"
# From inside, port 80 also answers the health check of updaters from before Caddy
# (up to v0.5.0), or they put the old version back. Not under any other name.
curl -sf http://127.0.0.1/health | grep -q "\"version\": \"$version\""
[ "$(curl -s -o /dev/null -w "%{http_code}" "http://$name/health")" = 308 ]
curl -sfI "$base/" | grep -qi '^strict-transport-security: max-age='
jar=$(mktemp)
pw=$(cat "$rootfs/var/lib/printserver/admin/initial-password")
cups_login=$(grep "^admin:" "$rootfs/etc/shadow")
code() { curl -s -o /dev/null -w "%{http_code}" "$@"; }
post() { curl -s -b "$jar" -c "$jar" -H "Content-Type: application/json" "$@"; }
curl -sf $base/health | grep -q "\"version\": \"$version\""
curl -sf $base/ | grep -q "<title>Print server</title>"
for f in app.js app.css theme.js shell.js printserver.css; do curl -sf -o /dev/null "$base/$f"; done
[ "$(code $base/api/state)" = 401 ]
[ "$(post -o /dev/null -w "%{http_code}" -d '{"password":"wrong"}' $base/api/login)" = 401 ]
# The generated password signs in, but the page does nothing until it is replaced.
post -f -d "{\"password\":\"$pw\"}" $base/api/login | grep -q '"must_change": true'
grep -q "ps_session" "$jar" && grep "ps_session" "$jar" | awk '{ exit !($4 == "TRUE") }'   # a Secure cookie, over Caddy's https
[ "$(code -b "$jar" $base/api/state)" = 403 ]
# 4 characters are enough. CUPS's own login (user admin) is not the page's to change.
post -f -d "{\"current\":\"$pw\",\"new\":\"abcd\"}" $base/api/password >/dev/null
[ ! -e "$rootfs/var/lib/printserver/admin/must-change-password" ]
[ ! -e "$rootfs/var/lib/printserver/admin/initial-password" ]
[ "$(grep "^admin:" "$rootfs/etc/shadow")" = "$cups_login" ]
curl -sf -b "$jar" $base/api/state | tee "$rootfs/tmp/state.json" | python3 -m json.tool >/dev/null
python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); assert s["update"]["installed"]==sys.argv[2] and s["password_file"] is False, s' \
	"$rootfs/tmp/state.json" "$version"
# The page can't start an update; it only creates the empty requests systemd acts on.
[ "$(post -o /dev/null -w "%{http_code}" -d '{}' $base/api/update/run)" = 400 ]
post -o /dev/null -d '{}' $base/api/services/cups/restart &
asked=$!
for _ in $(seq 1 50); do [ -e "$rootfs/var/lib/printserver/actions/restart-cups" ] && break; sleep 0.1; done
[ "$(stat -c %s "$rootfs/var/lib/printserver/actions/restart-cups")" = 0 ]
wait "$asked"
[ "$(post -o /dev/null -w "%{http_code}" -d '{}' $base/api/services/ssh/restart)" = 400 ]
# From the Proxmox host, reset-password sets both passwords again.
chroot "$rootfs" printserver-admin reset-password | grep -q "New admin password"
[ "$(grep "^admin:" "$rootfs/etc/shadow")" != "$cups_login" ]
echo "first boot and the admin page work in $tpl"
