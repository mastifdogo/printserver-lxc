#!/bin/sh
# On the Proxmox host, as root: downloads the application's container template
# from its GitHub repository, private or public, and hands a new container the
# read-only GitHub token its updater needs, before the container first starts.
#
#   sh pve-template.sh download         # the template, into /var/lib/vz/template/cache
#   pct create <ctid> local:vztmpl/debian-13-myapp_amd64.tar.zst ...
#   sh pve-template.sh token <ctid>     # the token, into the container; also gives it this host's time zone
#   pct start <ctid>
#   sh pve-template.sh update <ctid>  # install the newest release, now and later
#   sh pve-template.sh backup <ctid> <host-folder>   # a NAS folder for backups, at /backup
#   sh pve-template.sh share <ctid> <host-folder> <path>   # a NAS folder at any other path
#
# The token is read from GITHUB_TOKEN, or asked for (not shown as it is typed).
# Use a fine-grained token with read-only access to Contents of this one
# repository. It goes only to api.github.com, never on a command line.
#
# A repository that is still private has no public download link, and fetching
# this script needs the token too:
#   curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
#     -o pve-template.sh https://api.github.com/repos/<owner>/<repo>/contents/deploy/pve-template.sh
#
# Needs curl and perl (with JSON::PP), which every Proxmox host has.
set -eu

REPO=${REPO:-mastifdogo/printserver-lxc}                 # owner/name of the GitHub repository
APP=${APP:-printserver}                         # the app's name: /etc/<app>/github-token in the container
TAG=lxc-template                          # the fixed release that carries the template
FILE=debian-13-${APP}_amd64.tar.zst
CACHE=${CACHE:-/var/lib/vz/template/cache}
API=https://api.github.com

BACKUP_UID=990                          # the user the app writes to the NAS folder as, inside the container
APP_USER=printserver

die() { echo "pve-template: $*" >&2; exit 1; }
usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

token() {
	t=${GITHUB_TOKEN:-}
	if [ -z "$t" ]; then
		[ -t 0 ] || die "set GITHUB_TOKEN (a read-only GitHub token for $REPO)"
		printf 'GitHub token for %s (not shown): ' "$REPO" >&2
		stty -echo 2>/dev/null || true
		IFS= read -r t || true
		stty echo 2>/dev/null || true
		echo >&2
	fi
	t=$(printf '%s' "$t" | tr -d ' \t\r\n')
	printf '%s' "$t" | grep -Eqx '[A-Za-z0-9_]{20,255}' || die "that doesn't look like a GitHub token (github_pat_... or ghp_...)"
	TOKEN=$t
}

# A header file, so the token is never on a command line.
auth_file() {
	AUTH=$(mktemp)
	trap 'rm -f "$AUTH"' EXIT
	(umask 077 && printf 'Authorization: Bearer %s\n' "$TOKEN" >"$AUTH")
}

download() {
	token
	auth_file
	tmp=$(mktemp -d)
	trap 'rm -f "$AUTH"; rm -rf "$tmp"' EXIT
	code=$(curl -sS -o "$tmp/release.json" -w '%{http_code}' --max-time 30 -H @"$AUTH" \
		-H 'Accept: application/vnd.github+json' "$API/repos/$REPO/releases/tags/$TAG") || die "GitHub could not be reached"
	case $code in
	200) ;;
	401) die "GitHub refused the token (expired or deleted?)" ;;
	404) die "$REPO has no $TAG release, or the token can't read $REPO (it needs Contents: read)" ;;
	*) die "GitHub answered $code" ;;
	esac
	asset_id() { perl -MJSON::PP -e 'my $r = decode_json(do { local $/; <STDIN> }); for (@{$r->{assets}}) { if ($_->{name} eq $ARGV[0]) { print $_->{id}; last } }' "$1" <"$tmp/release.json"; }
	tid=$(asset_id "$FILE")
	sid=$(asset_id SHA256SUMS)
	[ -n "$tid" ] || die "the $TAG release of $REPO has no $FILE"
	[ -n "$sid" ] || die "the $TAG release of $REPO has no SHA256SUMS to check the download with"
	get() { curl -fSL --progress-bar --max-time 3600 -H @"$AUTH" -H 'Accept: application/octet-stream' -o "$2" "$API/repos/$REPO/releases/assets/$1"; }
	echo "Downloading $FILE from $REPO..."
	get "$tid" "$tmp/$FILE" || die "the download failed"
	get "$sid" "$tmp/SHA256SUMS" 2>/dev/null || die "could not download SHA256SUMS"
	want=$(awk -v f="$FILE" '$2 == f || $2 == "*"f { print $1 }' "$tmp/SHA256SUMS")
	got=$(sha256sum "$tmp/$FILE" | cut -d' ' -f1)
	[ -n "$want" ] && [ "$want" = "$got" ] || die "checksum mismatch: the download is not what the release lists"
	echo "Checksum matches."
	mkdir -p "$CACHE"
	mv "$tmp/$FILE" "$CACHE/$FILE"
	chmod 0644 "$CACHE/$FILE"
	echo "Saved $CACHE/$FILE"
	echo "Create the container from local:vztmpl/$FILE, then: sh $0 token <ctid>"
}

give_token() {
	ctid=${1:-}
	echo "$ctid" | grep -Eqx '[0-9]{3,9}' || die "usage: $0 token <ctid>"
	pct config "$ctid" >/dev/null 2>&1 || die "there is no container $ctid"
	token
	if pct status "$ctid" | grep -q running; then
		printf '%s\n' "$TOKEN" | pct exec "$ctid" -- sh -c "umask 077 && mkdir -p /etc/$APP && cat >/etc/$APP/github-token.tmp && mv /etc/$APP/github-token.tmp /etc/$APP/github-token"
		echo "Saved the token in container $ctid. The next update uses it: sh $0 update $ctid"
		return
	fi
	# A new container is on UTC until it is told otherwise: give it this host's
	# time zone, unless one was chosen. Proxmox applies it at every start.
	if ! pct config "$ctid" | grep -q '^timezone:'; then
		pct set "$ctid" --timezone host || echo "Note: could not set the time zone; the container stays on UTC (pct set $ctid --timezone <Area/City>)." >&2
	fi
	# Stopped (just created): write into its root filesystem, owned by the
	# container's root (a mapped uid in an unprivileged container).
	pct mount "$ctid" >/dev/null
	root=/var/lib/lxc/$ctid/rootfs
	rc=0
	(
		set -e
		# Never through a link the container made: it would lead somewhere on this host.
		[ -d "$root/etc" ] && [ ! -L "$root/etc" ] && [ ! -L "$root/etc/$APP" ] || exit 1
		owner=$(stat -c '%u:%g' "$root/etc")
		[ -d "$root/etc/$APP" ] || { mkdir "$root/etc/$APP"; chown "$owner" "$root/etc/$APP"; chmod 0755 "$root/etc/$APP"; }
		[ ! -L "$root/etc/$APP/github-token" ] || exit 1
		(umask 077 && printf '%s\n' "$TOKEN" >"$root/etc/$APP/github-token")
		chown "$owner" "$root/etc/$APP/github-token"
		chmod 0600 "$root/etc/$APP/github-token"
	) || rc=$?
	pct unmount "$ctid" >/dev/null || true
	[ "$rc" = 0 ] || die "could not write the token into container $ctid"
	echo "Saved the token in container $ctid. Start it, then: sh $0 update $ctid"
}

# Says how to let this host's root into $dir on the NAS, and stops.
no_access() {
	cat >&2 <<EOT
This host itself can't $* $dir.
It belongs to uid $(stat -c %u "$dir"), and the NAS takes this host for someone else.
Simplest, with nothing to change on the NAS: a new folder, which belongs to the
right user from the start:
  mkdir $(dirname "$dir")/$APP-new
and give that one instead. What is in the old folder stays there.
If that mkdir is refused too, let Proxmox's root in on the NAS: set the export's
Maproot User and Group to a NAS user that may write there, with an id below
100000 (TrueNAS: Shares -> NFS -> the export -> Advanced; plain Linux:
root_squash,anonuid=<uid>,anongid=<gid>). Not Mapall: that would let every uid
in, the containers' too.
Then run this again.
EOT
	die "nothing was changed"
}

# A folder on the NAS, passed into the container read-write at <path>: /backup
# for backups, or any other (DMS's documents at /data). The folder is usually
# inside an NFS share the Proxmox host mounts under Datacenter -> Storage ->
# Add -> NFS, at /mnt/pve/<storage id>.
#
# The container's uids never reach the NAS. Between the share and the container
# sits a bindfs mount on this host (a systemd service, nas-share-<ctid>-<name>):
# inside the container everything in the folder belongs to the app's user, and
# on the NAS everything is written by this host's root, whoever wrote it. So
# the NAS needs to let one user in, Proxmox, and a process that got out of the
# container (uid 100000 and up here) has no rights on the share. Proxmox's own
# idmap= mount option would do the same, but the kernel doesn't support it on NFS.
SHARES=/run/nas-share
UNITS=/etc/systemd/system

add_share() {
	ctid=${1:-}
	dir=${2:-}
	at=${3:-}
	echo "$ctid" | grep -Eqx '[0-9]{3,9}' && [ -n "$dir" ] && [ -n "$at" ] || die "usage: $0 backup <ctid> <host-folder>   or   $0 share <ctid> <host-folder> <path in the container>"
	printf '%s' "$at" | grep -Eqx '(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+' || die "$at is not a usable path in the container"
	pct config "$ctid" >/dev/null 2>&1 || die "there is no container $ctid"
	[ -d "$dir" ] || die "$dir is not a folder on this host (add the NFS share under Datacenter -> Storage first; it appears in /mnt/pve/<id>; then make a folder in it: mkdir -p /mnt/pve/<id>/$APP)"
	# There, but closed to this host: the NAS lets its root in as someone else.
	(cd "$dir") 2>/dev/null || no_access open
	dir=$(cd "$dir" && pwd -P)
	printf '%s' "$dir" | grep -Eqx '(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+' || die "$dir: use a folder whose path has only letters, digits, _ . and -"
	case $dir/ in "$SHARES"/*) die "$dir is already a passed-in folder; give the folder on the NAS itself" ;; esac
	case $dir in /mnt/*) ;; *) echo "Note: $dir is not under /mnt; make sure it is on the NAS, not this host's own disk." >&2 ;; esac
	fs=$(stat -f -c %T "$dir" 2>/dev/null || echo unknown)
	[ "$fs" = nfs ] || echo "Note: $dir is on a $fs filesystem, not NFS. It belongs on the NAS, away from this host's disks." >&2
	top=$(findmnt -n -o TARGET -T "$dir" | tail -n 1)
	[ "$dir" != "$top" ] || die "$dir is the whole share; make a folder in it for this container: mkdir $dir/$APP"

	cfg=$(pct config "$ctid")
	slot=$(printf '%s\n' "$cfg" | grep -E "^mp[0-9]+: .*[ ,]mp=$at/?(,|\$)" | head -n 1 | cut -d: -f1)
	if [ -z "$slot" ]; then
		n=0
		while printf '%s\n' "$cfg" | grep -q "^mp$n:"; do n=$((n + 1)); done
		[ "$n" -le 255 ] || die "container $ctid has no free mount point"
		slot=mp$n
	fi

	if ! command -v bindfs >/dev/null 2>&1; then
		echo "Installing bindfs on this host (a small Debian package)..."
		# The update may fail and still do its job: without a subscription,
		# Proxmox's enterprise repository refuses, Debian's doesn't.
		if ! apt-get install -y -q bindfs >/dev/null 2>&1; then
			apt-get update -q >/dev/null 2>&1 || true
			apt-get install -y -q bindfs >/dev/null || die "could not install bindfs (nothing was changed). Try: apt update; apt install bindfs"
		fi
	fi

	# This host's root must be able to write there itself: that is who the NAS sees.
	probe=.pve-template-write-test.$$
	if ! (: >"$dir/$probe") 2>/dev/null; then
		no_access write to
	fi
	rm -f "$dir/$probe"
	# Nobody but the owner's side: a container's uid on this host gets nothing.
	chmod o= "$dir" 2>/dev/null || true
	case $(stat -c %A "$dir") in *---) ;; *) echo "Note: could not close $dir to other users; on the NAS, remove \"other\" permissions from it." >&2 ;; esac

	# The app's user as this host numbers it (+100000 for an unprivileged container).
	host_uid=$BACKUP_UID
	if printf '%s\n' "$cfg" | grep -q '^unprivileged: 1'; then host_uid=$((100000 + BACKUP_UID)); fi
	name=$ctid$(printf '%s' "$at" | tr / -)
	unit=nas-share-$name.service
	view=$SHARES/$name
	new=$(mktemp)
	cat >"$new" <<EOT
# Made by pve-template.sh ($APP). Run that again to change it.
[Unit]
Description=$dir for container $ctid at $at, written to the NAS as this host
Wants=network-online.target
After=network-online.target remote-fs.target pve-cluster.service pvestatd.service
Before=pve-guests.service

[Service]
Type=forking
TimeoutStartSec=180
# The share first: Proxmox mounts its NFS storages when asked for their status.
ExecStartPre=/bin/sh -c 'i=0; until mountpoint -q $top && test -d $dir; do i=\$\$((i+1)); test \$\$i -le 30 || exit 1; timeout 20 pvesm status >/dev/null 2>&1; sleep 2; done'
ExecStartPre=-/bin/umount -l $view
ExecStartPre=/bin/mkdir -p -m 0700 $SHARES
ExecStartPre=/bin/mkdir -p $view
# g+rD: the folder's group on the NAS may read what the app writes (e.g. to see
# the backups from a desktop over SMB); the container's own rights don't change.
ExecStart=$(command -v bindfs) --force-user=$host_uid --force-group=$host_uid --create-as-mounter --create-with-perms=g+rD --chown-ignore --chgrp-ignore $dir $view
ExecStopPost=-/bin/umount -l $view
# Gone when the share is: the container then refuses to start rather than
# write to this host's disk.
ExecStopPost=-/bin/rmdir $view
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOT
	changed=no
	if ! cmp -s "$new" "$UNITS/$unit" || ! mountpoint -q "$view"; then
		changed=yes
		install -m 0644 "$new" "$UNITS/$unit"
		systemctl daemon-reload
		systemctl enable -q "$unit"
		systemctl restart "$unit" || { rm -f "$new"; die "could not start $unit: journalctl -u $unit"; }
	fi
	rm -f "$new"

	# A write as the app's user, as the container will do it, and whose it became.
	# (Entered as root: a container's uid can't reach $SHARES from this host.)
	if (cd "$view" && setpriv --reuid="$host_uid" --regid="$host_uid" --clear-groups sh -c ": >$probe") 2>/dev/null; then
		owner=$(stat -c %u "$dir/$probe")
		rm -f "$dir/$probe"
	else
		die "the app's user can't write through $view: journalctl -u $unit (the container was not changed)"
	fi
	[ "$owner" != "$host_uid" ] || die "files still arrive on the NAS as uid $host_uid (the container was not changed)"

	want="$view,mp=$at"
	if [ "$(printf '%s\n' "$cfg" | sed -n "s/^$slot: //p")" != "$want" ]; then
		changed=yes
		pct set "$ctid" "-$slot" "$want"
	fi
	echo "Container $ctid: $dir is at $at ($slot). The NAS sees uid $owner, never the container's."
	if [ "$changed" = yes ] && pct status "$ctid" | grep -q running; then
		echo "Restart the container to use it: pct reboot $ctid"
	fi
	if [ "$owner" -ge 100000 ]; then
		cat <<EOT
WARNING: it works, but the NAS takes this host for uid $owner, and ids from
100000 up are the containers' own on this host: a process that got out of a
container could match it. On the NAS, set the export's Maproot User (and not
Mapall) to a user with an id below 100000, and make that user the owner of the
folder and everything in it. No chown on this host is needed.
EOT
	elif [ -n "$(find "$dir" -uid +99999 -print -quit 2>/dev/null)" ]; then
		echo "Files from before still belong to a container's uid. After the restart, once:"
		echo "  chown -R $owner:$(stat -c %g "$dir") $dir     (refused? then change the owner on the NAS)"
	fi
	echo "Then check it: pct exec $ctid -- runuser -u $APP_USER -- sh -c 'touch $at/.test && rm $at/.test' && echo writable"
}

add_backup() {
	[ "$#" = 2 ] || die "usage: $0 backup <ctid> <host-folder>"
	add_share "$1" "$2" /backup
	echo "and press Back up now in the app."
}

# Installs the newest release in the container. This is the only way it is
# updated: nothing inside the container can start an update.
update() {
	ctid=${1:-}
	echo "$ctid" | grep -Eqx '[0-9]{3,9}' || die "usage: $0 update <ctid>"
	pct config "$ctid" >/dev/null 2>&1 || die "there is no container $ctid"
	pct status "$ctid" | grep -q running || die "container $ctid is not running: pct start $ctid"
	pct exec "$ctid" -- "/usr/local/sbin/$APP-update" install || die "the update did not go through (see above)"
	# A backup folder passed in directly still sends the container's uid to the NAS.
	dir=$(pct config "$ctid" | sed -n 's/^mp[0-9]*: \([^,]*\),\(.*,\)\{0,1\}mp=\/backup\(,.*\)\{0,1\}$/\1/p' | head -n1)
	case $dir in
	'' | "$SHARES"/*) ;;
	*)
		echo "The backup folder is passed in the old way: the NAS sees the container's uid, and"
		echo "backups may be refused. Once, on this host:"
		echo "  sh $0 backup $ctid $dir && pct reboot $ctid"
		;;
	esac
}

[ "$(id -u)" = 0 ] || die "run this as root on the Proxmox host"
case ${1:-} in
download) download ;;
token) shift; give_token "$@" ;;
backup) shift; add_backup "$@" ;;
share) shift; add_share "$@" ;;
update) shift; update "$@" ;;
*) usage ;;
esac
