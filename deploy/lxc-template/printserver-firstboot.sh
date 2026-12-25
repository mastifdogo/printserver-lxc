#!/bin/sh
# First boot of a container made from the template. Installed as
# /usr/local/sbin/printserver-firstboot and run once by
# printserver-firstboot.service, before CUPS. It gives every container its own:
#   - SSH host keys (if Proxmox didn't make them) and TLS key
#   - admin password (the admin page, and user "admin" on the CUPS pages),
#     generated into a file only root and the page can read; the first sign-in
#     asks for a new one
# The template may be months old: "sh pve-template.sh update <ctid>" on the
# Proxmox host then installs the newest release. The container can't by itself.
# Safe to run again: it stops at once if the state file exists, and each step
# checks before it acts. Works without systemd, so it can be tried in a chroot.
set -eu

APP=printserver
# On the container's own disk (nothing here is ever a mount from the host).
STATE=/var/lib/$APP/provisioned
ADMIN_USER="admin"

log() { echo "$APP-firstboot: $*"; }
[ -f "$STATE" ] && { log "already provisioned"; exit 0; }

if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
	log "generating SSH host keys"
	ssh-keygen -A
fi

# HTTPS for the admin page: the certificate's names (hostname, <hostname>.lan,
# its addresses), Caddy's configuration and this container's own certificate
# authority, made here and never in the template. The page moves to
# 127.0.0.1:8080; Caddy, which starts after this, answers on 80 and 443.
log "setting up HTTPS"
printserver-tls setup
[ -s /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt ] || { log "Caddy did not create its certificate authority"; exit 1; }

# The login for changing things in CUPS (adding a printer, its settings).
# Printing and scanning themselves need no login.
if ! id "$ADMIN_USER" >/dev/null 2>&1; then
	log "creating the CUPS login '$ADMIN_USER'"
	useradd --create-home --shell /bin/bash --groups lpadmin "$ADMIN_USER"
fi
# The admin page's password and, the same at first, the one of CUPS's own pages.
# The first sign-in on the page asks the admin to choose their own there.
if [ ! -s /var/lib/$APP/admin/admin.hash ]; then
	log "making the first password"
	printserver-admin reset-password >/dev/null
fi

# Where the admin page is, and the root's fingerprint, in /etc/motd and above
# the console's login prompt, so nobody has to log in to find the page.
sh /usr/local/share/$APP/motd.sh

# Last, so a run that failed part-way is tried again at the next boot.
mkdir -p "$(dirname "$STATE")"
date -u +%Y-%m-%dT%H:%M:%SZ >"$STATE"
log "done"
