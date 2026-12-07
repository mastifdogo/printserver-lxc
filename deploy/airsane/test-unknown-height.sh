#!/bin/sh
# Scans from SANE's test scanner through an airsaned binary and checks a
# picture comes back, with the page height known to the backend and with it
# unknown ("hand-scanner", which is how a sheet-fed scanner reports it).
#
#   test-unknown-height.sh /path/to/airsaned
set -eu
bin=$1
d=$(mktemp -d)
port=8097
trap 'kill "$pid" 2>/dev/null || true; rm -rf "$d"' EXIT
mkdir "$d/sane"
echo test >"$d/sane/dll.conf"
cp /etc/sane.d/test.conf "$d/sane/"
: >"$d/ignore.conf"
: >"$d/access.conf"
pid=""

scan() { # scan HAND-SCANNER FORMAT -> the picture in $d/page
	[ -z "$pid" ] || { kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; }
	printf 'hand-scanner %s\n' "$1" >"$d/options.conf"
	SANE_CONFIG_DIR="$d/sane" "$bin" --listen-port=$port --mdns-announce=false --hotplug=false --network-hotplug=false \
		--options-file="$d/options.conf" --ignore-list="$d/ignore.conf" --access-file="$d/access.conf" >"$d/log" 2>&1 &
	pid=$!
	for _ in $(seq 1 40); do
		curl -sf -o /dev/null "localhost:$port/eSCL/ScannerCapabilities" && break
		sleep 0.5
	done
	loc=$(curl -s -D - -o /dev/null -H 'Content-Type: text/xml' "localhost:$port/eSCL/ScanJobs" -d "<?xml version=\"1.0\"?>
<scan:ScanSettings xmlns:scan=\"http://schemas.hp.com/imaging/escl/2011/05/03\" xmlns:pwg=\"http://www.pwg.org/schemas/2010/12/sm\">
<pwg:Version>2.0</pwg:Version><pwg:InputSource>Platen</pwg:InputSource><scan:ColorMode>RGB24</scan:ColorMode>
<scan:XResolution>100</scan:XResolution><scan:YResolution>100</scan:YResolution>
<pwg:DocumentFormat>$2</pwg:DocumentFormat></scan:ScanSettings>" | tr -d '\r' | sed -n 's/^[Ll]ocation: //p')
	case "$loc" in http*) loc="/${loc#http*://*/}" ;; esac
	[ -n "$loc" ] || { echo "airsaned refused the scan job" >&2; cat "$d/log" >&2; exit 1; }
	code=$(curl -s -o "$d/page" -w '%{http_code}' "localhost:$port$loc/NextDocument")
	size=$(stat -c %s "$d/page")
	echo "height $([ "$1" = yes ] && echo unknown || echo known), $2: HTTP $code, $size bytes"
	[ "$code" = 200 ] && [ "$size" -gt 1000 ] || { echo "no picture came back" >&2; cat "$d/log" >&2; exit 1; }
}

scan no image/jpeg
head -c 3 "$d/page" | od -An -tx1 | grep -q 'ff d8 ff' || { echo "not a JPEG" >&2; exit 1; }
scan yes image/jpeg
head -c 3 "$d/page" | od -An -tx1 | grep -q 'ff d8 ff' || { echo "not a JPEG" >&2; exit 1; }
scan yes application/pdf
head -c 4 "$d/page" | grep -q '%PDF' || { echo "not a PDF" >&2; exit 1; }
echo "airsaned handles an unknown page height"
