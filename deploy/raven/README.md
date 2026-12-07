# Raven Compact scanner support

The Raven Compact (USB `0638:3200`) is an Avision sheet-fed scanner that
stock SANE refuses. These files come from the raven-driver project (MIT, see
`LICENSE`; the commit is in `SOURCE-COMMIT`):

| File | What it does |
|---|---|
| `build-sane-avision.sh`, `sane-patches/` | Rebuild SANE's avision backend with the Compact added, its firmware's two fatal commands skipped, and brightness and colour-fringe correction. |
| `make-flatfield.py`, `measure-color-fringe.py` | Make the two correction profiles from calibration scans. The admin page runs them. |
| `build-backend.sh` | Runs the build inside Debian for a release; the result (`prebuilt/`, not kept in git) travels in the release tarball and `deploy/install.sh` installs it. |

`build-sane-avision.sh` differs from raven-driver's in one place: the
`RAVEN_DUPLEX` switch for trying out double-sided scanning.

Over USB only, with the scanner's own Wi-Fi switched off.
