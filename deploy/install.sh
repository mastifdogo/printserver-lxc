#!/bin/sh
# Installs or updates the print server's own files on a Debian system that
# already has CUPS, AirSane and the rest (a container made from the
# template). The template build runs it, and so does every update:
#
#   sh deploy/install.sh
#
# Safe to run again. It never touches the printers that were set up.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "install.sh: run as root" >&2; exit 1; }
src=$(cd "$(dirname "$0")/.." && pwd)
dep="$src/deploy"
share=/usr/local/share/printserver
lib=/usr/local/lib/printserver
log() { echo "printserver install: $*"; }

# The admin page and the updater are Python (standard library only).
if ! command -v python3 >/dev/null 2>&1; then
	log "installing python3"
	apt-get update -q >/dev/null
	DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends python3 >/dev/null
fi
command -v python3 >/dev/null 2>&1 || { echo "install.sh: python3 could not be installed" >&2; exit 1; }

install -d "$share" /var/lib/printserver
install -d -m 0755 /etc/printserver
first_install=1
[ -f /etc/systemd/system/printserver-admin.service ] && first_install=0

# Programs.
rm -rf "$lib.new"
mkdir -p "$lib.new"
cp -R "$src/app/." "$lib.new/"
find "$lib.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$lib.old"
[ -d "$lib" ] && mv "$lib" "$lib.old"
mv "$lib.new" "$lib"
rm -rf "$lib.old"
# The Raven Compact's calibration tools sit beside the admin page that runs them.
mkdir -p "$lib/raven"
cp "$dep/raven/make-flatfield.py" "$dep/raven/measure-color-fringe.py" "$lib/raven/"
for prog in admin update; do
	printf '#!/bin/sh\nexec python3 %s/printserver_%s.py "$@"\n' "$lib" "$prog" >"/usr/local/sbin/printserver-$prog"
	chmod 0755 "/usr/local/sbin/printserver-$prog"
done
install -m 0755 "$dep/files/printserver-status" /usr/local/bin/printserver-status
install -m 0755 "$dep/lxc-template/printserver-firstboot.sh" /usr/local/sbin/printserver-firstboot

# Units.
for unit in printserver-admin.service printserver-update.service printserver-update-check.service \
	printserver-update-check.timer ipp-usb-standalone.service; do
	install -m 0644 "$dep/files/$unit" "/etc/systemd/system/$unit"
done
install -m 0644 "$dep/lxc-template/printserver-firstboot.service" /etc/systemd/system/printserver-firstboot.service
install -d /etc/systemd/system/cups.service.d /etc/systemd/system/tailscaled.service.d
install -m 0644 "$dep/lxc-template/printserver-after-firstboot.conf" /etc/systemd/system/cups.service.d/firstboot.conf
install -m 0644 "$dep/files/tailscaled-needs-tun.conf" /etc/systemd/system/tailscaled.service.d/needs-tun.conf

# CUPS's configuration is replaced only while it is still the one this
# project installed; a file someone edited is left alone.
cups=/etc/cups/cupsd.conf
if [ "${PRINTSERVER_FRESH:-0}" = 1 ] || { [ -f "$share/cupsd.conf.shipped" ] && cmp -s "$cups" "$share/cupsd.conf.shipped"; } ||
	cmp -s "$cups" "$dep/files/cupsd.conf"; then
	install -m 0644 "$dep/files/cupsd.conf" "$cups"
	install -m 0644 "$dep/files/cupsd.conf" "$share/cupsd.conf.shipped"
else
	log "$cups was changed by hand: left as it is (this release's version is $cups.printserver-new)"
	install -m 0644 "$dep/files/cupsd.conf" "$cups.printserver-new"
fi

# ipp-usb puts driverless USB devices on the network, not only on localhost.
if [ -f /etc/ipp-usb/ipp-usb.conf ]; then
	sed -i 's/^\([[:space:]]*interface[[:space:]]*=\).*/\1 all/' /etc/ipp-usb/ipp-usb.conf
fi
# Avahi's process limit counts every container that shares the user mapping.
if [ -f /etc/avahi/avahi-daemon.conf ]; then
	sed -i 's/^rlimit-nproc=/#rlimit-nproc=/' /etc/avahi/avahi-daemon.conf
fi

# The Raven Compact (Avision 0638:3200) needs SANE's avision backend rebuilt
# with it added (deploy/raven). The release carries that backend ready-made
# for one version of SANE; it replaces the system's only when that is the
# version installed. dpkg-divert keeps a Debian update from undoing it.
raven_so=$(ls "$dep"/raven/prebuilt/libsane-avision.so.1.* 2>/dev/null | head -n1 || true)
if [ -n "$raven_so" ]; then
	sane_dir=$(dirname "$(ls /usr/lib/*/sane/libsane-avision.so.1 2>/dev/null | head -n1)" 2>/dev/null || true)
	target="$sane_dir/$(basename "$raven_so")"
	if [ -n "$sane_dir" ] && [ "$sane_dir" != . ] && { [ -e "$target" ] || [ -e "$target.debian" ]; }; then
		if ! dpkg-divert --list "$target" | grep -q .; then
			dpkg-divert --quiet --add --rename --divert "$target.debian" "$target"
		fi
		install -m 0644 "$raven_so" "$target"
		install -d "$share/raven-sane.d"
		echo avision >"$share/raven-sane.d/dll.conf"
		grep -viE '^[[:space:]]*usb[[:space:]]+0x0638[[:space:]]+0x3200' /etc/sane.d/avision.conf >"$share/raven-sane.d/avision.conf" 2>/dev/null || : >"$share/raven-sane.d/avision.conf"
		cat "$dep/raven/prebuilt/version" >"$share/raven-backend"
		log "Raven Compact scanner driver installed ($(cat "$share/raven-backend"))"
	else
		log "Raven Compact driver not installed: it is built for $(cat "$dep/raven/prebuilt/version" 2>/dev/null), and this system has a different SANE"
	fi
fi

# AirSane with this project's patch (deploy/airsane), in place of the one the
# server has. Written beside it and moved over, so a running airsaned is not
# disturbed until it is restarted below.
air="$dep/airsane/prebuilt/airsaned"
if [ -f "$air" ] && [ -x /usr/local/bin/airsaned ]; then
	if ldd "$air" 2>/dev/null | grep -q 'not found'; then
		log "AirSane not updated: this system lacks a library the new one needs"
	else
		install -m 0755 "$air" /usr/local/bin/airsaned.new
		mv -f /usr/local/bin/airsaned.new /usr/local/bin/airsaned
		cat "$dep/airsane/prebuilt/version" >"$share/airsane"
		log "AirSane installed ($(cat "$share/airsane"))"
	fi
fi

if [ ! -f /etc/printserver/printserver.env ]; then
	(umask 077 && cat >/etc/printserver/printserver.env <<'ENV'
# Settings for the print server's updater. All optional.
# A GitHub token, only needed if the update check says GitHub's hourly limit is used up:
#GITHUB_TOKEN=
ENV
	)
fi

# A container made before the admin page existed: give the page the
# password first boot made.
if [ ! -s /etc/printserver/admin.hash ] && [ -s /root/printserver-admin-password ] && id admin >/dev/null 2>&1; then
	log "setting the admin page's password from /root/printserver-admin-password"
	/usr/local/sbin/printserver-admin set-password --keep-file </root/printserver-admin-password
fi

[ -f "$src/VERSION" ] && install -m 0644 "$src/VERSION" "$share/version"

systemctl enable printserver-firstboot.service printserver-admin.service printserver-update-check.timer \
	ipp-usb-standalone.service >/dev/null 2>&1 || true

if [ -d /run/systemd/system ]; then
	systemctl daemon-reload
	systemctl start printserver-update-check.timer || true
	[ "$first_install" = 1 ] && ! grep -q 'Admin page' /etc/motd 2>/dev/null && sed -i 's|^  What the server sees:|  Admin page: https://<address>/        same login\n  What the server sees:|' /etc/motd 2>/dev/null || true
	systemctl try-restart airsaned.service || true
	# Last: the admin page may be what started this update.
	systemctl restart --no-block printserver-admin.service
fi
log "installed $(cat "$share/version" 2>/dev/null || echo '(no version)')"
