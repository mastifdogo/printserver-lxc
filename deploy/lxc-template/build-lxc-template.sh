#!/usr/bin/env bash
# Builds the print server's Proxmox LXC template (a Debian rootfs .tar.zst):
# CUPS (printing), ipp-usb and AirSane (scanning), Avahi (advertising on the
# LAN) and Tailscale (installed, not logged in).
#
# Run as root on Debian or Ubuntu, with network access:
#   apt install mmdebstrap zstd git curl gpg
#   make release VERSION=v1.0.0
#   sudo deploy/lxc-template/build-lxc-template.sh --release dist/printserver-v1.0.0.tar.gz
#   python3 deploy/lxc-template/check-template.py dist/debian-13-printserver_v1.0.0_amd64.tar.zst
#
# The template holds no secrets: SSH host keys, machine-id, TLS keys and the
# admin password are made by each new container at first boot
# (printserver-firstboot).
set -euo pipefail

APP=printserver
# --variant=apt installs almost nothing, so everything is listed.
PACKAGES=(
	# a bootable container Proxmox can configure, with a console login
	systemd-sysv dbus login passwd adduser iproute2 iputils-ping ifupdown isc-dhcp-client
	openssh-server ca-certificates curl less nano procps tzdata usbutils python3
	# outside access through the VPS: the admin page checks Pocket ID tokens (outside_auth.py)
	python3-jwt python3-cryptography
	# printing
	cups cups-client cups-filters ipp-usb ssl-cert
	printer-driver-gutenprint printer-driver-brlaser printer-driver-splix
	printer-driver-hpcups printer-driver-escpr foomatic-db-compressed-ppds openprinting-ppds
	# scanning
	sane-utils sane-airscan libsane-hpaio
	# what airsaned links against (named here so removing the compiler keeps them)
	libsane1 libjpeg62-turbo libpng16-16t64 libavahi-client3 libusb-1.0-0
	# advertising on the LAN
	avahi-daemon avahi-utils libnss-mdns
	# openssl prints the HTTPS root's fingerprint (Caddy itself is the Caddy
	# project's package, installed by deploy/install.sh: deploy/caddy-install.sh)
	openssl
)
# Only needed to compile AirSane; removed again before the image is packed.
BUILD_DEPS=(cmake make g++ libsane-dev libjpeg-dev libpng-dev libavahi-client-dev libusb-1.0-0-dev)
AIRSANE_REPO=https://github.com/SimulPiscator/AirSane.git
AIRSANE_REF="" # default: the commit in deploy/airsane/COMMIT, which unknown-height.patch is made for
# The print server's own units are enabled by deploy/install.sh.
UNITS=(cups.service avahi-daemon.service airsaned.service ssh.service)
# Files that must exist in the finished image; the build fails if one is missing.
REQUIRE=(
	usr/bin/login sbin/init usr/sbin/sshd usr/sbin/cupsd usr/sbin/ipp-usb usr/sbin/avahi-daemon
	usr/bin/scanimage usr/local/bin/airsaned usr/bin/tailscale usr/sbin/tailscaled
	usr/bin/python3 usr/local/sbin/printserver-firstboot usr/local/bin/printserver-status
	usr/local/sbin/printserver-admin usr/local/sbin/printserver-update usr/local/sbin/printserver-backup
	usr/local/lib/printserver/nfs_client.py
	usr/local/lib/printserver/backup_folder.py
	usr/local/lib/printserver/printserver_admin.py usr/local/lib/printserver/static/index.html
	etc/systemd/system/printserver-firstboot.service etc/systemd/system/printserver-admin.service
	etc/systemd/system/printserver-restart@.path etc/systemd/system/printserver-restart@.service
	etc/systemd/system/printserver-backup-collect.service etc/printserver/update-repo
	etc/systemd/system/printserver-backup.service etc/systemd/system/printserver-backup.timer
	etc/systemd/system/printserver-backup.path var/lib/printserver/backup-config
	var/lib/printserver/admin var/lib/printserver/actions usr/local/share/printserver/version
	usr/bin/caddy usr/bin/openssl usr/local/sbin/printserver-tls usr/local/share/printserver/motd.sh
	etc/systemd/system/caddy.service.d/printserver.conf usr/local/share/printserver/caddy-install.sh
)
# Run once inside the finished image, before it is packed: the admin page's and
# the updater's code load with the image's Python, and SANE answers.
SMOKE_TEST='cd /tmp && python3 -c "import sys; sys.path.insert(0, \"/usr/local/lib/printserver\"); import printserver_admin, printserver_update, printserver_raven, printserver_backup, printserver_setup, service_user, cups_policy, nfs_client, outside_auth, jwt" \&\& scanimage --version'
# Tailscale's package signing key. The build stops if the downloaded key isn't this one.
TAILSCALE_KEY_FPR=2596A99EAAB33821893C0A79458CA832957F5868

SUITE=trixie # Debian 13
ARCH=amd64
MIRROR=http://deb.debian.org/debian
OUT_DIR=""
RELEASE=""
VERSION=""

usage() {
	cat <<USAGE
Usage: $0 --release FILE [options]

  --release FILE     the release tarball from "make release" (dist/printserver-<version>.tar.gz)
  --version V        version in the file name (default: from the tarball's name)
  --airsane-ref REF  AirSane branch, tag or commit to build (default: the one in deploy/airsane/COMMIT)
  --mirror URL       Debian mirror (default: $MIRROR)
  --out DIR          output directory (default: ./dist)
USAGE
}
die() { echo "ERROR: $*" >&2; exit 1; }
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

while [ $# -gt 0 ]; do
	case "$1" in
	--release) RELEASE=${2:?}; shift ;;
	--version) VERSION=${2:?}; shift ;;
	--airsane-ref) AIRSANE_REF=${2:?}; shift ;;
	--mirror) MIRROR=${2:?}; shift ;;
	--out) OUT_DIR=${2:?}; shift ;;
	-h | --help) usage; exit 0 ;;
	*) usage >&2; die "unknown option: $1" ;;
	esac
	shift
done

[ "$(id -u)" -eq 0 ] || die "run as root (mmdebstrap runs the install inside the image)"
for tool in mmdebstrap zstd git curl gpg; do
	command -v "$tool" >/dev/null || die "$tool not found: apt install mmdebstrap zstd git curl gpg"
done
[ -f "$RELEASE" ] || die "--release FILE is required (make release VERSION=v1.2.3)"
[ -n "$VERSION" ] || VERSION=$(basename "$RELEASE" | sed -n 's/^printserver-\(.*\)\.tar\.gz$/\1/p')
[ -n "$VERSION" ] || die "can't tell the version from $RELEASE; pass --version"
OS_VERSION=13

OUT_DIR=${OUT_DIR:-$PWD/dist}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/release"
mkdir -p "$stage"
tar -xzf "$RELEASE" -C "$stage" --strip-components=1
[ -f "$stage/deploy/install.sh" ] || die "$RELEASE has no deploy/install.sh"
[ "$(cat "$stage/VERSION" 2>/dev/null)" = "$VERSION" ] || die "$RELEASE says it is version '$(cat "$stage/VERSION" 2>/dev/null)', not $VERSION"

# Sources name Debian's keyring explicitly, so the build works on an Ubuntu
# machine too. The keyring package also goes in the image.
keyring=/usr/share/keyrings/debian-archive-keyring.gpg
[ -s "$keyring" ] || die "$keyring not found on this machine: apt install debian-archive-keyring (from the release being built)"
sources=(
	"deb [signed-by=$keyring] $MIRROR $SUITE main"
	"deb [signed-by=$keyring] $MIRROR $SUITE-updates main"
	"deb [signed-by=$keyring] http://security.debian.org/debian-security $SUITE-security main"
)
pkg_list=$(IFS=,; echo "${PACKAGES[*]},debian-archive-keyring")

log "fetching Tailscale's package key"
ts_key="$work/tailscale-archive-keyring.gpg"
curl -fsSL --retry 5 --retry-all-errors --max-time 120 \
	"https://pkgs.tailscale.com/stable/debian/$SUITE.noarmor.gpg" -o "$ts_key"
[ -s "$ts_key" ] || die "Tailscale's key came back empty"
command -v gpg >/dev/null || die "gpg not found: apt install gpg (to check Tailscale's key)"
gpg --show-keys --with-colons "$ts_key" 2>/dev/null | grep -q "^fpr:::::::::$TAILSCALE_KEY_FPR:" ||
	die "the key from pkgs.tailscale.com is not Tailscale's ($TAILSCALE_KEY_FPR); if Tailscale changed its key, check the new one and update TAILSCALE_KEY_FPR"

[ -n "$AIRSANE_REF" ] || AIRSANE_REF=$(cat "$stage/deploy/airsane/COMMIT")
log "fetching AirSane ($AIRSANE_REF)"
git clone --quiet "$AIRSANE_REPO" "$work/airsane"
git -C "$work/airsane" checkout --quiet "$AIRSANE_REF"
git -C "$work/airsane" apply "$stage/deploy/airsane/unknown-height.patch" || die "deploy/airsane/unknown-height.patch does not apply to AirSane $AIRSANE_REF"
airsane_commit=$(git -C "$work/airsane" rev-parse HEAD)
log "AirSane is at $airsane_commit"
rm -rf "$work/airsane/.git"

name="debian-$OS_VERSION-${APP}_${VERSION}_$ARCH.tar.zst"
mkdir -p "$OUT_DIR"
output="$OUT_DIR/$name"

# --- In-image customisation (runs on the build host; $1 is the image's root) ------
cat >"$work/customize.sh" <<CUSTOMIZE
#!/bin/sh
set -eu
root=\$1
in_root() { chroot "\$root" env DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 "\$@"; }
# From inside the image: a path through an absolute symlink means what it will mean in the container.
need() { in_root test -e "/\$1" || { echo "the image is missing /\$1" >&2; exit 1; }; }

# Name resolution for the installs below, and no service may start in the image.
made_resolv=0
if [ ! -s "\$root/etc/resolv.conf" ]; then cp /etc/resolv.conf "\$root/etc/resolv.conf"; made_resolv=1; fi
made_policy=0
if [ ! -e "\$root/usr/sbin/policy-rc.d" ]; then
	printf '#!/bin/sh\nexit 101\n' >"\$root/usr/sbin/policy-rc.d"
	chmod +x "\$root/usr/sbin/policy-rc.d"
	made_policy=1
fi

# Tailscale, from its own package source (kept, so apt upgrade updates it).
install -m 0644 "$ts_key" "\$root/usr/share/keyrings/tailscale-archive-keyring.gpg"
echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian $SUITE main" \\
	>"\$root/etc/apt/sources.list.d/tailscale.list"
in_root apt-get update -q >/dev/null
in_root apt-get install -y -q tailscale >/dev/null
need usr/sbin/tailscaled
# AirSane (shares SANE scanners as AirScan/eSCL): not in Debian, so compiled here.
in_root apt-get install -y -q ${BUILD_DEPS[*]} >/dev/null
mkdir -p "\$root/usr/src/airsane"
cp -R "$work/airsane/." "\$root/usr/src/airsane/"
in_root sh -c 'mkdir /usr/src/airsane/build && cd /usr/src/airsane/build && cmake -DCMAKE_BUILD_TYPE=Release .. >/dev/null && make -j"\$(nproc)" >/dev/null && make install >/dev/null'
rm -rf "\$root/usr/src/airsane"
in_root apt-get purge -y -q --autoremove ${BUILD_DEPS[*]} >/dev/null
in_root apt-get clean
need usr/local/bin/airsaned
if in_root ldd /usr/local/bin/airsaned | grep 'not found'; then
	echo "airsaned lost a library when the compiler was removed" >&2; exit 1
fi
[ -e "\$root/usr/lib/systemd/system/airsaned.service" ] || [ -e "\$root/etc/systemd/system/airsaned.service" ] ||
	{ echo "AirSane installed no airsaned.service" >&2; exit 1; }
install -d "\$root/usr/local/share/$APP"
echo "$airsane_commit" >"\$root/usr/local/share/$APP/airsane-commit"

# The print server's own files, put in place by the installer that updates
# also use: one way to install.
mkdir -p "\$root/opt/$APP-release"
cp -R "$stage/." "\$root/opt/$APP-release/"
in_root env PRINTSERVER_FRESH=1 sh /opt/$APP-release/deploy/install.sh
rm -rf "\$root/opt/$APP-release"
in_root cupsd -t >/dev/null 2>&1 || { echo "cupsd rejects deploy/files/cupsd.conf:" >&2; in_root cupsd -t >&2 || true; exit 1; }
grep -Eq '^[[:space:]]*interface[[:space:]]*= all' "\$root/etc/ipp-usb/ipp-usb.conf" ||
	{ echo "could not set 'interface = all' in ipp-usb.conf" >&2; exit 1; }
in_root systemctl enable ${UNITS[*]} >/dev/null 2>&1
if [ -e "$stage/deploy/airsane/prebuilt/version" ]; then need usr/local/share/$APP/airsane; fi
in_root grep -qa 'image height was unknown' /usr/local/bin/airsaned || { echo "airsaned lacks the unknown-height patch" >&2; exit 1; }
# The Raven Compact backend travels in the release when the workflow built it.
if [ -e "$stage/deploy/raven/prebuilt/version" ]; then
	need usr/local/share/$APP/raven-backend
	in_root sh -c 'grep -qa "raven: " "\$(readlink -f /usr/lib/*/sane/libsane-avision.so.1)"' ||
		{ echo "the Raven Compact backend is not in place" >&2; exit 1; }
	in_root dpkg-divert --list | grep -q libsane-avision || { echo "the avision backend is not diverted" >&2; exit 1; }
fi
for u in printserver-firstboot.service printserver-admin.service caddy.service printserver-restart@cups.path printserver-restart@avahi-daemon.path printserver-restart@airsaned.path printserver-restart@ipp-usb-standalone.path printserver-backup.timer printserver-backup.path ipp-usb-standalone.service; do
	in_root systemctl is-enabled "\$u" >/dev/null || { echo "\$u is not enabled in the image" >&2; exit 1; }
done

# The admin page's user has the fixed ids the NAS sees, and nothing in the image can start an update.
[ "\$(in_root id printserver)" = "uid=990(printserver) gid=990(printserver) groups=990(printserver)" ] ||
	{ echo "the user printserver is not 990:990, or is in other groups" >&2; exit 1; }
if ls "\$root"/etc/systemd/system/printserver-update* "\$root"/etc/systemd/system/*.wants/printserver-update* >/dev/null 2>&1; then
	echo "the image has a unit that starts updates" >&2; exit 1
fi

cat >"\$root/etc/motd" <<'MOTD'

  Print server: first-boot setup has not finished yet.
  Check:  systemctl status printserver-firstboot

MOTD

[ "\$made_policy" = 1 ] && rm -f "\$root/usr/sbin/policy-rc.d"
[ "\$made_resolv" = 1 ] && rm -f "\$root/etc/resolv.conf"
in_root sh /usr/local/share/$APP/caddy-install.sh --check || { echo "the image does not have the pinned Caddy" >&2; exit 1; }

# What a person finds missing only on their own server: check it now.
for f in ${REQUIRE[*]}; do need "\$f"; done
# HTTPS: Caddy may open 80 and 443 as its own user, and no certificate
# authority is in the image. Running caddy, even "caddy validate", creates
# one: nothing in the build may do that (first boot does, in each container).
[ "\$(in_root id -un caddy)" = caddy ] || { echo "the image has no caddy user" >&2; exit 1; }
in_root sh -c 'grep -q "^AmbientCapabilities=.*CAP_NET_BIND_SERVICE" /usr/lib/systemd/system/caddy.service /lib/systemd/system/caddy.service 2>/dev/null' ||
	{ echo "caddy.service does not grant CAP_NET_BIND_SERVICE" >&2; exit 1; }
for d in var/lib/caddy/.local var/lib/caddy/.config root/.local/share/caddy root/.config/caddy; do
	[ ! -e "\$root/\$d" ] || { echo "the image contains Caddy data (/\$d): a certificate authority must never be built in" >&2; exit 1; }
done
if find "\$root/var/lib/caddy" "\$root/root" "\$root/etc/caddy" \\( -name '*.key' -o -name 'root.crt' -o -name 'intermediate.crt' \\) 2>/dev/null | grep -q .; then
	echo "the image contains certificate or key files under /var/lib/caddy, /root or /etc/caddy" >&2; exit 1
fi
in_root sh -c '$SMOKE_TEST' >/dev/null || { echo "the smoke test failed inside the image" >&2; exit 1; }

# Nothing that must be unique per container, and no caches.
rm -f "\$root"/etc/ssh/ssh_host_*
rm -f "\$root/etc/ssl/private/ssl-cert-snakeoil.key" "\$root/etc/ssl/certs/ssl-cert-snakeoil.pem"
rm -rf "\$root"/etc/cups/ssl/* "\$root"/var/lib/tailscale/*
rm -rf "\$root"/var/lib/printserver/admin/* "\$root"/var/lib/printserver/actions/* "\$root"/var/lib/printserver/calibration/* "\$root"/var/lib/printserver/backup-config/* "\$root"/var/lib/printserver/backup-status/* "\$root"/var/cache/printserver-update/*
find "\$root/usr/local/lib/$APP" -name __pycache__ -prune -exec rm -rf {} +
: >"\$root/etc/machine-id"
rm -f "\$root/var/lib/dbus/machine-id" "\$root/etc/hostname"
rm -rf "\$root"/var/lib/apt/lists/* "\$root"/var/cache/apt/*.bin "\$root"/var/cache/apt/archives/*.deb
find "\$root/var/log" -type f -exec truncate -s 0 {} +
rm -rf "\$root"/tmp/* "\$root"/var/tmp/* "\$root/root/.bash_history"
CUSTOMIZE
chmod +x "$work/customize.sh"

log "building $name (Debian $OS_VERSION, $ARCH)"
mmdebstrap \
	--variant=apt \
	--architectures="$ARCH" \
	--include="$pkg_list" \
	--skip=output/dev \
	--dpkgopt='path-exclude=/usr/share/man/*' \
	--dpkgopt='path-exclude=/usr/share/doc/*' \
	--dpkgopt='path-include=/usr/share/doc/*/copyright' \
	--dpkgopt='path-exclude=/usr/share/locale/*' \
	--dpkgopt='path-include=/usr/share/locale/locale.alias' \
	--customize-hook="$work/customize.sh \"\$1\"" \
	"$SUITE" "$output" "${sources[@]}"

echo "$airsane_commit" >"$OUT_DIR/airsane-commit"
log "template written: $output ($(du -h "$output" | cut -f1))"
cat <<NEXT

Check it:    python3 deploy/lxc-template/check-template.py $output --require usr/sbin/cupsd --require usr/local/sbin/printserver-update
Use it:      copy to /var/lib/vz/template/cache/ on the Proxmox host; see README.md
NEXT
