#!/bin/sh
# Builds SANE's avision backend with the Raven Compact added, for the Debian
# release the template is built on. Run as root inside that Debian (the
# release workflow uses a debian:trixie container):
#
#   docker run --rm -v "$PWD:/src" debian:trixie sh /src/deploy/raven/build-backend.sh
#
# Result: deploy/raven/prebuilt/libsane-avision.so.1.<sane version> and
# deploy/raven/prebuilt/version. deploy/install.sh puts it in place.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null
apt-get install -y -q --no-install-recommends ca-certificates sane-utils libsane1 build-essential git autoconf automake \
	libtool autoconf-archive autopoint gettext pkg-config libusb-1.0-0-dev python3 >/dev/null

export HOME=/tmp/raven-home RAVEN_BUILD_DIR=/tmp/raven-build RAVEN_LIB_DIR=/tmp/raven-out
mkdir -p "$HOME"
bash "$here/build-sane-avision.sh"

built=$(readlink -f "$RAVEN_LIB_DIR/libsane-avision.so.1")
system=$(readlink -f /usr/lib/*/sane/libsane-avision.so.1)
[ "$(basename "$built")" = "$(basename "$system")" ] ||
	{ echo "built $(basename "$built") but Debian has $(basename "$system")" >&2; exit 1; }
grep -qa 'raven: ' "$built" || { echo "the built backend has no Raven support in it" >&2; exit 1; }

# It must load with the libraries Debian's own backend uses.
python3 -c 'import ctypes, os, sys; ctypes.CDLL(sys.argv[1], mode=os.RTLD_NOW)' "$built" ||
	{ echo "the rebuilt avision backend does not load" >&2; exit 1; }
cp "$built" "$system"
scanimage -L >/dev/null 2>&1 || { echo "scanimage fails with the rebuilt backend in place" >&2; exit 1; }

mkdir -p "$here/prebuilt"
rm -f "$here"/prebuilt/libsane-avision.so.1.*
cp "$built" "$here/prebuilt/"
echo "SANE $(scanimage --version | sed -n 's/.*(sane-backends) \([0-9][0-9.]*[0-9]\).*/\1/p' | head -n1), raven-driver $(cut -c1-12 "$here/SOURCE-COMMIT")" >"$here/prebuilt/version"
chmod -R a+rX "$here/prebuilt"
echo "built: $(cat "$here/prebuilt/version")"
