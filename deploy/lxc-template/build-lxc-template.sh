#!/usr/bin/env bash
# Builds the print server's Proxmox LXC template (a Debian rootfs .tar.zst):
# CUPS (printing), ipp-usb and AirSane (scanning), Avahi (advertising on the
# LAN) and Tailscale (installed, not logged in).
#
# Run as root on Debian or Ubuntu, with network access:
#   apt install mmdebstrap zstd git curl
#   sudo deploy/lxc-template/build-lxc-template.sh --version v1.0.0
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
	openssh-server ca-certificates curl less nano procps tzdata usbutils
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
)
# Only needed to compile AirSane; removed again before the image is packed.
BUILD_DEPS=(cmake make g++ libsane-dev libjpeg-dev libpng-dev libavahi-client-dev libusb-1.0-0-dev)
AIRSANE_REPO=https://github.com/SimulPiscator/AirSane.git
AIRSANE_REF=master
UNITS=(printserver-firstboot.service cups.service avahi-daemon.service airsaned.service ipp-usb-standalone.service ssh.service)
# Files that must exist in the finished image; the build fails if one is missing.
REQUIRE=(
	usr/bin/login sbin/init usr/sbin/sshd usr/sbin/cupsd usr/sbin/ipp-usb usr/sbin/avahi-daemon
	usr/bin/scanimage usr/local/bin/airsaned usr/bin/tailscale usr/sbin/tailscaled
	usr/local/sbin/printserver-firstboot usr/local/bin/printserver-status
	etc/systemd/system/printserver-firstboot.service
)

SUITE=trixie # Debian 13
ARCH=amd64
MIRROR=http://deb.debian.org/debian
OUT_DIR=""
VERSION=""

usage() {
	cat <<USAGE
Usage: $0 --version V [options]

  --version V        version in the file name, e.g. v1.0.0
  --airsane-ref REF  AirSane branch, tag or commit to build (default: $AIRSANE_REF)
  --mirror URL       Debian mirror (default: $MIRROR)
  --out DIR          output directory (default: ./dist)
USAGE
}
die() { echo "ERROR: $*" >&2; exit 1; }
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

while [ $# -gt 0 ]; do
	case "$1" in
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
for tool in mmdebstrap zstd git curl; do
	command -v "$tool" >/dev/null || die "$tool not found: apt install mmdebstrap zstd git curl"
done
[ -n "$VERSION" ] || die "--version is required"
OS_VERSION=13

here=$(cd "$(dirname "$0")" && pwd)
files="$here/files"
OUT_DIR=${OUT_DIR:-$PWD/dist}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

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
if command -v gpg >/dev/null; then
	gpg --show-keys "$ts_key" 2>/dev/null | grep -qi tailscale || die "the file from pkgs.tailscale.com is not Tailscale's key"
fi

log "fetching AirSane ($AIRSANE_REF)"
git clone --quiet "$AIRSANE_REPO" "$work/airsane"
git -C "$work/airsane" checkout --quiet "$AIRSANE_REF"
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
need() { [ -e "\$root/\$1" ] || { echo "the image is missing /\$1" >&2; exit 1; }; }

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
# tailscaled needs /dev/net/tun, which the Proxmox host passes in. Until
# then it stays quiet instead of failing over and over.
install -d "\$root/etc/systemd/system/tailscaled.service.d"
install -m 0644 "$files/tailscaled-needs-tun.conf" "\$root/etc/systemd/system/tailscaled.service.d/needs-tun.conf"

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
echo "$VERSION" >"\$root/usr/local/share/$APP/version"

# CUPS: listen on the network, share printers, admin pages for the LAN and the tailnet.
install -m 0644 "$files/cupsd.conf" "\$root/etc/cups/cupsd.conf"
in_root cupsd -t >/dev/null 2>&1 || { echo "cupsd rejects files/cupsd.conf:" >&2; in_root cupsd -t >&2 || true; exit 1; }

# ipp-usb: a container gets no udev events, so it runs all the time instead
# of being started when a device is plugged in. "interface = all" puts a
# driverless (IPP-over-USB) printer/scanner straight on the network.
need etc/ipp-usb/ipp-usb.conf
sed -i 's/^\([[:space:]]*interface[[:space:]]*=\).*/\1 all/' "\$root/etc/ipp-usb/ipp-usb.conf"
grep -Eq '^[[:space:]]*interface[[:space:]]*= all' "\$root/etc/ipp-usb/ipp-usb.conf" ||
	{ echo "could not set 'interface = all' in ipp-usb.conf" >&2; exit 1; }
install -m 0644 "$files/ipp-usb-standalone.service" "\$root/etc/systemd/system/ipp-usb-standalone.service"

# Avahi: its process limit counts every container on the host that shares
# the same user mapping, so in an unprivileged container it stops the daemon.
need etc/avahi/avahi-daemon.conf
sed -i 's/^rlimit-nproc=/#rlimit-nproc=/' "\$root/etc/avahi/avahi-daemon.conf"

# First-boot setup; CUPS waits for it.
install -m 0755 "$here/$APP-firstboot.sh" "\$root/usr/local/sbin/$APP-firstboot"
install -m 0644 "$here/$APP-firstboot.service" "\$root/etc/systemd/system/$APP-firstboot.service"
install -d "\$root/etc/systemd/system/cups.service.d"
install -m 0644 "$here/$APP-after-firstboot.conf" "\$root/etc/systemd/system/cups.service.d/firstboot.conf"
install -m 0755 "$files/printserver-status" "\$root/usr/local/bin/printserver-status"
in_root systemctl enable ${UNITS[*]} >/dev/null 2>&1

cat >"\$root/etc/motd" <<'MOTD'

  Print server: first-boot setup has not finished yet.
  Check:  systemctl status printserver-firstboot

MOTD

[ "\$made_policy" = 1 ] && rm -f "\$root/usr/sbin/policy-rc.d"
[ "\$made_resolv" = 1 ] && rm -f "\$root/etc/resolv.conf"

# What a person finds missing only on their own server: check it now.
for f in ${REQUIRE[*]}; do need "\$f"; done

# Nothing that must be unique per container, and no caches.
rm -f "\$root"/etc/ssh/ssh_host_*
rm -f "\$root/etc/ssl/private/ssl-cert-snakeoil.key" "\$root/etc/ssl/certs/ssl-cert-snakeoil.pem"
rm -rf "\$root"/etc/cups/ssl/* "\$root"/var/lib/tailscale/*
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

Check it:    python3 deploy/lxc-template/check-template.py $output
Use it:      copy to /var/lib/vz/template/cache/ on the Proxmox host; see README.md
NEXT
