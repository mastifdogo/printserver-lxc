# AirSane, patched

AirSane shares the server's scanners on the network. It is built from the
commit in `COMMIT` with one patch:

`unknown-height.patch`: a sheet-fed scanner (the Raven Compact, through
SANE's avision backend) can't say how long the page is before it has
scanned it, and reports the height as unknown. AirSane then discarded every
line and sent an empty page ("the scanner stopped with HTTP 200" in Ledger).
With the patch it holds such an image in memory until the scanner reports
its end, then encodes it.

`build-airsane.sh` builds and tests it for a release
(`test-unknown-height.sh` scans from SANE's test scanner both ways); the
result (`prebuilt/`, not kept in git) travels in the release tarball and
`deploy/install.sh` installs it.
