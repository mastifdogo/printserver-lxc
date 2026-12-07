#!/bin/sh
# Builds AirSane (shares SANE scanners as AirScan/eSCL) for the Debian release
# the template is built on, with unknown-height.patch applied, and tests it.
# Run as root inside that Debian:
#
#   docker run --rm -v "$PWD:/src" debian:trixie sh /src/deploy/airsane/build-airsane.sh
#
# Result: deploy/airsane/prebuilt/airsaned and .../version. deploy/install.sh
# puts it in place of the airsaned a server already has, so an update can
# carry a fix to it.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
commit=$(cat "$here/COMMIT")
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null
apt-get install -y -q --no-install-recommends ca-certificates git curl cmake make g++ sane-utils libsane-dev libjpeg-dev \
	libpng-dev libavahi-client-dev libusb-1.0-0-dev >/dev/null

rm -rf /tmp/airsane
git clone --quiet https://github.com/SimulPiscator/AirSane.git /tmp/airsane
git -C /tmp/airsane checkout --quiet "$commit"
git -C /tmp/airsane apply "$here/unknown-height.patch"
mkdir /tmp/airsane/build
cd /tmp/airsane/build
cmake -DCMAKE_BUILD_TYPE=Release .. >/dev/null
make -j"$(nproc)" >/dev/null

sh "$here/test-unknown-height.sh" /tmp/airsane/build/airsaned

mkdir -p "$here/prebuilt"
cp /tmp/airsane/build/airsaned "$here/prebuilt/airsaned"
echo "AirSane $(echo "$commit" | cut -c1-12) + unknown-height.patch" >"$here/prebuilt/version"
chmod -R a+rX "$here/prebuilt"
echo "built: $(cat "$here/prebuilt/version")"
