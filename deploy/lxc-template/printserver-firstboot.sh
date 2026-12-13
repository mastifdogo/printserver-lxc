#!/bin/sh
# First boot of a container made from the template. Installed as
# /usr/local/sbin/printserver-firstboot and run once by
# printserver-firstboot.service, before CUPS. It gives every container its own:
#   - SSH host keys (if Proxmox didn't make them) and TLS key
#   - admin password (the admin page, and user "admin" on the CUPS pages),
#     generated into a root-only file; the first sign-in asks for a new one
# and then asks the updater to install the newest release (the template may
# be months old).
# Safe to run again: it stops at once if the state file exists, and each step
# checks before it acts. Works without systemd, so it can be tried in a chroot.
set -eu

APP=printserver
# On the container's own disk (nothing here is ever a mount from the host).
STATE=/var/lib/$APP/provisioned
ADMIN_USER="admin"
PW_FILE=/root/$APP-admin-password

log() { echo "$APP-firstboot: $*"; }
[ -f "$STATE" ] && { log "already provisioned"; exit 0; }

if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
	log "generating SSH host keys"
	ssh-keygen -A
fi

if [ ! -s /etc/ssl/private/ssl-cert-snakeoil.key ] && command -v make-ssl-cert >/dev/null 2>&1; then
	log "generating this container's TLS key"
	make-ssl-cert generate-default-snakeoil --force-overwrite >/dev/null 2>&1 || log "WARNING: make-ssl-cert failed (CUPS makes its own certificate anyway)"
fi

# The login for changing things in CUPS (adding a printer, its settings).
# Printing and scanning themselves need no login.
if ! id "$ADMIN_USER" >/dev/null 2>&1; then
	log "creating the CUPS login '$ADMIN_USER'"
	useradd --create-home --shell /bin/bash --groups lpadmin "$ADMIN_USER"
fi
if [ ! -s "$PW_FILE" ]; then
	pw=$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | cut -c1-16)
	[ "${#pw}" -ge 12 ] || { log "could not make a password"; exit 1; }
	(umask 077 && printf '%s\n' "$pw" >"$PW_FILE")
	printf '%s:%s\n' "$ADMIN_USER" "$pw" | chpasswd
fi
# The admin page keeps its own copy of the password (hashed).
# The first sign-in with it asks the admin to choose their own.
if [ ! -s /etc/printserver/admin.hash ]; then
	/usr/local/sbin/printserver-admin set-password --keep-file --must-change <"$PW_FILE"
fi

cat >/etc/motd <<MOTD

  Print server                       (addresses: hostname -I)
  Admin page: https://<address>/       printers, scanners, updates
              password: in $PW_FILE (you then choose your own)
  CUPS pages: https://<address>:631/   user $ADMIN_USER, same password
  Scanner:    http://<address>:8090/   scan from a browser
  What the server sees:   printserver-status
  Tailscale:  tailscale up             (after the host passes in /dev/net/tun)
  Lost the password:      printserver-admin reset-password
  Logs:       journalctl -u cups -u airsaned -u ipp-usb-standalone
  Updates:    journalctl -u printserver-update   (or the page's Updates)

MOTD

# Above the console's login prompt, so nobody has to log in to find the page.
# agetty replaces \4 with the container's IPv4 address each time it draws it.
cat >/etc/issue <<ISSUE
Debian GNU/Linux \\n \\l

  Print server: open https://\\4/ in a web browser
  (the first password: pct exec <ctid> -- cat $PW_FILE on the Proxmox host)

ISSUE

# Install the newest release now: printserver-update.path starts the updater
# as soon as the file appears; it waits for the network, and the admin page's
# Updates page shows how it went.
if [ -d /var/lib/$APP/update-config ]; then
	log "asking the updater to install the newest release"
	: >/var/lib/$APP/update-config/run-now
fi

# Last, so a run that failed part-way is tried again at the next boot.
mkdir -p "$(dirname "$STATE")"
date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE"
log "done"
