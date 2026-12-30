#!/bin/sh
# Installs or updates the print server's own files on a Debian system that
# already has CUPS, AirSane and the rest (a container made from the
# template). The template build runs it, and so does every update:
#
#   sh deploy/install.sh
#
# Safe to run again. It never touches the printers that were set up.
set -eu
# Whatever the caller's is: with umask 000 the programs' folder was writable by everyone.
umask 022

[ "$(id -u)" -eq 0 ] || { echo "install.sh: run as root" >&2; exit 1; }
src=$(cd "$(dirname "$0")/.." && pwd)
dep="$src/deploy"
share=/usr/local/share/printserver
lib=/usr/local/lib/printserver
log() { echo "printserver install: $*"; }
# If this script fails or the release doesn't start, updaters up to v0.7.0 write the
# version before over the installed files, and fail on a program that is running. So the
# file in place is never the one AirSane runs from: here, and once it is restarted below.
fresh_airsaned() {
	[ -x /usr/local/bin/airsaned ] || return 0
	cp -p /usr/local/bin/airsaned /usr/local/bin/airsaned.new
	mv -f /usr/local/bin/airsaned.new /usr/local/bin/airsaned
}
fresh_airsaned

# The admin page and the updater are Python (standard library only).
if ! command -v python3 >/dev/null 2>&1; then
	log "installing python3"
	apt-get update -q >/dev/null
	DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends python3 >/dev/null
fi
command -v python3 >/dev/null 2>&1 || { echo "install.sh: python3 could not be installed" >&2; exit 1; }
# The admin page and the backup run as the user printserver, 990:990. If that
# id is taken here, stop now, with nothing changed.
export PYTHONDONTWRITEBYTECODE=1
python3 "$src/app/printserver_setup.py" check
# PyJWT, for outside access through the VPS (outside_auth.py checks Pocket ID's
# token). Only needed once /etc/printserver/outside-auth.conf exists; if it can't
# be installed now the page still runs, and refuses to start once that file is there.
if ! python3 -c 'import jwt, cryptography' >/dev/null 2>&1; then
	log "installing python3-jwt"
	{ apt-get update -q >/dev/null &&
		DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends python3-jwt python3-cryptography >/dev/null; } ||
		log "python3-jwt could not be installed now; outside access through the VPS needs it"
fi
# HTTPS for the admin page goes through Caddy (printserver-tls): the Caddy
# project's own package, pinned by version and checksum (caddy-install.sh), not
# Debian's much older one. Done first: on a server from before it, if the
# download fails nothing has changed and the running version stays; a server
# that has Caddy already keeps it and is upgraded next time.
if ! sh "$dep/caddy-install.sh"; then
	command -v caddy >/dev/null 2>&1 || { echo "install.sh: Caddy could not be installed; nothing was changed" >&2; exit 1; }
	log "WARNING: Caddy was not upgraded; the installed one is kept"
fi

install -d "$share" /var/lib/printserver
install -d -m 0755 /etc/printserver
# The user printserver, its folders, and the files the admin page had in root's
# places while it ran as root. Before the programs are replaced: which ones are
# there now says whether that still has to be done (printserver_setup.py).
page_was_root=no
[ -d "$lib" ] && [ ! -e "$lib/service_user.py" ] && page_was_root=yes
python3 "$src/app/printserver_setup.py" migrate "$lib"
# The updater's root-only downloads and copies (printserver_update.py).
install -d -m 0700 /var/cache/printserver-update
# Where updates come from: root's file, never something the page writes.
# PRINTSERVER_UPDATE_REPO=owner/name sh deploy/install.sh changes it (a fork).
repo=${PRINTSERVER_UPDATE_REPO:-}
if [ -z "$repo" ] && [ ! -s /etc/printserver/update-repo ]; then
	repo=$(sed -n 's/^REPO=//p' /etc/printserver/printserver.env 2>/dev/null | tr -d "\"' " | tail -n1)
	repo=${repo:-mastifdogo/printserver-lxc}
fi
if [ -n "$repo" ]; then
	echo "$repo" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' || { echo "install.sh: '$repo' is not owner/name" >&2; exit 1; }
	echo "$repo" >/etc/printserver/update-repo
	chmod 0644 /etc/printserver/update-repo
fi

# CUPS's configuration is replaced only while it is still the one this
# project installed. One that was edited stays, but for the admin page's user,
# which is named in it so that the page can manage printers (cups_policy.py).
cups=/etc/cups/cupsd.conf
cups_before=$(cksum "$cups" 2>/dev/null || true)
if [ "${PRINTSERVER_FRESH:-0}" = 1 ] || { [ -f "$share/cupsd.conf.shipped" ] && cmp -s "$cups" "$share/cupsd.conf.shipped"; } ||
	cmp -s "$cups" "$dep/files/cupsd.conf"; then
	install -m 0644 "$dep/files/cupsd.conf" "$cups"
	install -m 0644 "$dep/files/cupsd.conf" "$share/cupsd.conf.shipped"
else
	log "$cups was changed by hand: kept (this release's version is $cups.printserver-new)"
	install -m 0644 "$dep/files/cupsd.conf" "$cups.printserver-new"
	cp -p "$cups" "$cups.before-update"
	if ! python3 "$src/app/cups_policy.py" "$cups"; then
		log "WARNING: the admin page can't do all it should with printers until $cups allows it"
	fi
	if ! cupsd -t >/dev/null 2>&1; then
		cp -p "$cups.before-update" "$cups"
		log "WARNING: CUPS rejected the change to $cups; it is as it was, and the admin page can't manage printers"
	fi
fi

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
# -s -E: Python otherwise also loads code from the home folder of whoever runs it
# (~/.local/lib/python*/site-packages) and from PYTHON* variables. The page's user can
# write to its home, and the step of a backup that runs as that user with the right to
# read every file (printserver-backup-collect.service) must not run what is put there.
for prog in admin update backup; do
	printf '#!/bin/sh\nexec python3 -sE %s/printserver_%s.py "$@"\n' "$lib" "$prog" >"/usr/local/sbin/printserver-$prog"
	chmod 0755 "/usr/local/sbin/printserver-$prog"
done
install -m 0755 "$dep/files/printserver-status" /usr/local/bin/printserver-status
install -m 0755 "$dep/lxc-template/printserver-firstboot.sh" /usr/local/sbin/printserver-firstboot
install -m 0755 "$dep/files/printserver-tls" /usr/local/sbin/printserver-tls
install -m 0755 "$dep/files/printserver-motd" "$share/motd.sh"
install -m 0755 "$dep/caddy-install.sh" "$share/caddy-install.sh"
# Caddy in front of the admin page: Debian's unit, pointed at our Caddyfile.
install -d /etc/systemd/system/caddy.service.d /etc/caddy/printserver
install -m 0644 "$dep/files/caddy-printserver.conf" /etc/systemd/system/caddy.service.d/printserver.conf

# Units.
# Older releases had a separate unit that only looked for updates; printserver-update.timer does that now.
if [ -e /etc/systemd/system/printserver-update-check.timer ]; then
	systemctl disable --now printserver-update-check.timer >/dev/null 2>&1 || true
	rm -f /etc/systemd/system/printserver-update-check.timer /etc/systemd/system/printserver-update-check.service \
		/etc/systemd/system/timers.target.wants/printserver-update-check.timer
	rm -f /var/lib/printserver/update-status.json
fi
# Updates start from the Proxmox host only (pve-template.sh update): releases
# until the page stopped running as root had units that started them from in here.
updating=no
if [ -d /run/systemd/system ]; then
	systemctl stop printserver-update.timer printserver-update.path >/dev/null 2>&1 || true
	case $(systemctl is-active printserver-update.service 2>/dev/null) in active | activating | deactivating) updating=yes ;; esac
fi
rm -f /etc/systemd/system/printserver-update.timer /etc/systemd/system/printserver-update.path
# The service itself may be what runs this installer: taking its file away would
# lose its time limit. Nothing starts it any more, and the next update removes it.
[ "$updating" = yes ] || rm -f /etc/systemd/system/printserver-update.service
if [ "$page_was_root" = no ]; then
	# Kept once, so that going back to the version before finds its units enabled.
	rm -f /etc/systemd/system/timers.target.wants/printserver-update.timer \
		/etc/systemd/system/paths.target.wants/printserver-update.path
	rm -rf /var/lib/printserver/update-config /var/lib/printserver/update-status
fi
rm -f /var/lib/printserver/backup.lock
for unit in printserver-admin.service "printserver-restart@.path" "printserver-restart@.service" \
	printserver-backup-collect.service printserver-backup.service printserver-backup.timer printserver-backup.path ipp-usb-standalone.service; do
	install -m 0644 "$dep/files/$unit" "/etc/systemd/system/$unit"
done
install -m 0644 "$dep/lxc-template/printserver-firstboot.service" /etc/systemd/system/printserver-firstboot.service
install -d /etc/systemd/system/cups.service.d /etc/systemd/system/tailscaled.service.d
install -m 0644 "$dep/lxc-template/printserver-after-firstboot.conf" /etc/systemd/system/cups.service.d/firstboot.conf
install -d /etc/systemd/system/airsaned.service.d
install -m 0644 "$dep/files/airsaned-stop.conf" /etc/systemd/system/airsaned.service.d/stop.conf
install -m 0644 "$dep/files/tailscaled-needs-tun.conf" /etc/systemd/system/tailscaled.service.d/needs-tun.conf

# The CUPS login (user admin) can't sign in over SSH.
install -d /etc/ssh/sshd_config.d
install -m 0644 "$dep/files/sshd-printserver.conf" /etc/ssh/sshd_config.d/printserver.conf
if [ -d /run/systemd/system ]; then
	# (sshd reads it again; connections that are open stay.)
	systemctl try-reload-or-restart ssh.service || log "WARNING: SSH was not reloaded: run  systemctl restart ssh"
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

# A container made before the admin page existed: give the page the
# password first boot made.
own=/var/lib/printserver/admin
if [ ! -s $own/admin.hash ] && [ -s $own/initial-password ] && id admin >/dev/null 2>&1; then
	log "setting the admin page's password from the one first boot made"
	/usr/local/sbin/printserver-admin set-password --keep-file --must-change <$own/initial-password
fi

[ -f "$src/VERSION" ] && install -m 0644 "$src/VERSION" "$share/version"

restarts="printserver-restart@cups.path printserver-restart@avahi-daemon.path printserver-restart@airsaned.path printserver-restart@ipp-usb-standalone.path"
# shellcheck disable=SC2086 # a list
systemctl enable $restarts printserver-firstboot.service printserver-admin.service printserver-backup.timer printserver-backup.path ipp-usb-standalone.service \
	caddy.service >/dev/null 2>&1 || true

# HTTPS through Caddy, on a running system (never in the template: first boot
# does it there, so that every container has its own certificate authority).
# On a server from before it: creates the authority, writes the names and
# PRINTSERVER_ADDR=127.0.0.1:8080, and swaps the page's own HTTPS for Caddy's.
# On one that has it already it changes nothing.
tls_new=no
if [ -d /run/systemd/system ] && command -v caddy >/dev/null 2>&1; then
	[ -s /etc/caddy/printserver/Caddyfile ] || tls_new=yes
	systemctl daemon-reload # setup may restart Caddy, which needs its new drop-in
	if out=$(/usr/local/sbin/printserver-tls setup 2>&1); then
		echo "$out" | sed 's/^/printserver install: /'
	else
		# The page keeps serving HTTPS itself (PRINTSERVER_ADDR is only set on success).
		log "WARNING: HTTPS through Caddy could not be set up: $out"
		log "fix it, then run: printserver-tls setup && systemctl restart printserver-admin caddy"
		tls_new=failed
	fi
fi

if [ -d /run/systemd/system ]; then
	systemctl daemon-reload
	# shellcheck disable=SC2086 # a list
	systemctl start $restarts printserver-backup.timer printserver-backup.path || true
	[ "$(cksum "$cups" 2>/dev/null || true)" = "$cups_before" ] || systemctl try-restart cups.service || true
	systemctl try-restart airsaned.service || true
	# systemctl returns a moment before the program itself runs.
	for _ in 1 2 3 4 5 6 7 8 9 10; do
		pid=$(systemctl show -p MainPID --value airsaned.service 2>/dev/null || true)
		case "$(readlink "/proc/${pid:-0}/exe" 2>/dev/null || true)" in */airsaned) break ;; esac
		sleep 0.5
	done
	fresh_airsaned
	if [ "$tls_new" = yes ]; then
		# The page held ports 80 and 443 itself until now: let go of them, then Caddy
		# takes them and the page comes back on 127.0.0.1:8080.
		systemctl stop printserver-admin.service || true
		systemctl restart caddy.service || log "WARNING: Caddy did not start: journalctl -u caddy"
	elif [ "$tls_new" = no ] && ! systemctl is-active --quiet caddy; then
		systemctl restart caddy.service || log "WARNING: Caddy did not start: journalctl -u caddy"
	fi
	if [ "$tls_new" != failed ]; then sh "$share/motd.sh" || true; fi
	if [ "$tls_new" = yes ]; then
		log "the admin page is now at $(/usr/local/sbin/printserver-tls url) with this container's own certificate."
		log "install its root on each device: http://$(/usr/local/sbin/printserver-tls names | head -n1)/ca.crt  SHA-256 $(/usr/local/sbin/printserver-tls fingerprint)"
	fi
	# Last. (The updater restarts it as well, and waits for it to answer.)
	systemctl restart --no-block printserver-admin.service
fi
log "installed $(cat "$share/version" 2>/dev/null || echo '(no version)')"
