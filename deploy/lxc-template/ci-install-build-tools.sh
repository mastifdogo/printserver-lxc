#!/usr/bin/env bash
# Installs mmdebstrap and the target suite's Debian archive keyring on a CI
# runner (Ubuntu), straight from deb.debian.org and checked against that
# suite's Packages file. The runner's own keyring doesn't know a new Debian
# release's signing keys. Used by .github/workflows/ci.yml and release.yml.
#
#   deploy/lxc-template/ci-install-build-tools.sh trixie
set -euo pipefail
suite=${1:-trixie}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
get() { curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 300 "$1" -o "$2"; }
get "https://deb.debian.org/debian/dists/$suite/main/binary-all/Packages.xz" "$work/Packages.xz"
for pkg in debian-archive-keyring mmdebstrap; do
	read -r file sum < <(xz -dc "$work/Packages.xz" | awk -v p="$pkg" '
		$1 == "Package:" { hit = ($2 == p) }
		hit && $1 == "Filename:" { f = $2 }
		hit && $1 == "SHA256:" { s = $2 }
		hit && f && s { print f, s; exit }') || true
	[ -n "${file:-}" ] || { echo "::error::$pkg not found on deb.debian.org"; exit 1; }
	get "https://deb.debian.org/debian/$file" "$work/$pkg.deb"
	echo "$sum  $work/$pkg.deb" | sha256sum -c -
done
# Their dependencies (perl, apt) are already on the runner.
sudo dpkg -i --force-depends "$work/debian-archive-keyring.deb" "$work/mmdebstrap.deb"
command -v zstd >/dev/null
command -v gpg >/dev/null
mmdebstrap --version
