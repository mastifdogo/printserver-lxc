# Print server for Proxmox

A Proxmox LXC template (Debian 13) that turns a USB printer/scanner plugged
into the Proxmox host into a network one:

- **Printing**: CUPS shares the printer and advertises it on the local
  network, so phones, Macs, Windows and Linux find it by themselves
  (AirPrint / IPP Everywhere).
- **Scanning**: AirSane shares the scanner as AirScan (eSCL), found by
  macOS, iOS, Windows and Linux, and has a web page to scan from a browser.
- **Modern devices** (IPP-over-USB, i.e. most printers sold as "AirPrint")
  are put on the network directly by ipp-usb, printing and scanning, with
  nothing to configure.
- **Raven Compact scanner**: this Avision-built sheet-fed scanner, which
  Linux does not support by itself, works over USB and is shared like any
  other scanner. The admin page calibrates its brightness and colours.
- **Admin page**: one password-protected page for all printers and
  scanners, the server's services and its backups. It runs without root
  ([what does run as root](#what-runs-as-root)).
- **Tailscale** is installed. After `tailscale up` the same server is
  reachable from your tailnet.

## Install

1. **Get the template.** It is in the
   [LXC template release](../../releases/tag/lxc-template), always under the
   same name. With the repository private there is no public link, so the
   download needs a GitHub token. Make one at
   <https://github.com/settings/personal-access-tokens/new>: a
   **fine-grained** token, *Only select repositories* →
   `mastifdogo/printserver-lxc`, *Repository permissions* → **Contents:
   Read-only**, nothing else. The same token goes into the container
   afterwards, for its updates. In the Proxmox node's shell:

   ```sh
   read -rs GITHUB_TOKEN && export GITHUB_TOKEN     # paste the token, then Enter
   for f in deploy/pve-template.sh deploy/host/pve-printserver-setup.sh; do
     curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
       -o /root/$(basename $f) https://api.github.com/repos/mastifdogo/printserver-lxc/contents/$f
   done
   sh /root/pve-template.sh download
   ```

   That saves `/var/lib/vz/template/cache/debian-13-printserver_amd64.tar.zst`
   after checking it against the release's `SHA256SUMS`. (While the
   repository is still public, `wget` of
   `https://github.com/mastifdogo/printserver-lxc/releases/download/lxc-template/debian-13-printserver_amd64.tar.zst`
   and of `.../pve-printserver-setup.sh` works too.) The template isn't
   rebuilt for every release: step 3 installs the newest
   release in the new container (it needs to reach github.com for that; see
   [Updates](#updates)).

2. **Create the container.** Create CT → the template → **Unprivileged:
   yes** → a root password (this is the console password) → 1 core, 512 MB
   memory, 4 GB disk, DHCP. Then Options → Features → **Nesting: on**. Or in
   the node's shell:

   ```sh
   pct create <ctid> local:vztmpl/debian-13-printserver_amd64.tar.zst \
     --hostname printserver --unprivileged 1 --features nesting=1 \
     --cores 1 --memory 512 --swap 256 --rootfs local-lvm:4 \
     --net0 name=eth0,bridge=vmbr0,ip=dhcp --timezone host --password
   ```

   `--timezone host` gives the container this host's time zone; without it
   the container is on UTC (the token step below sets it too).

3. **Pass the USB device and Tailscale's network device in.** A template
   can't carry this; it is set on the host, once. In the node's shell:

   ```sh
   sh /root/pve-printserver-setup.sh <ctid>
   sh /root/pve-template.sh token <ctid>     # the GitHub token, for its updates
   pct start <ctid>
   sh /root/pve-template.sh update <ctid>    # the newest release; the template may be older
   ```

   `pve-template.sh token` writes `/etc/printserver/github-token` inside the
   container (root-only), for updates from the private repository. A public
   one needs none.

   The script adds four lines to `/etc/pve/lxc/<ctid>.conf` (the host's USB
   devices and `/dev/net/tun`) and a udev rule on the host that lets the
   container use USB printers. For a scanner that is not also a printer, add
   its vendor id (the `04a9` in `ID 04a9:190d` from `lsusb`):
   `sh /root/pve-printserver-setup.sh <ctid> 04a9`.

4. **See what the server found.**

   ```sh
   pct exec <ctid> -- printserver-status
   ```

   It lists the USB devices, the printers CUPS can add, and the scanners.

5. **Open the admin page**: `https://<container address>/` (the
   container's console shows the address above its login prompt). Install
   the container's root certificate on your device first, or the browser
   warns: see [HTTPS](#https). The
   first password was generated for this container:

   ```sh
   pct exec <ctid> -- cat /var/lib/printserver/admin/initial-password
   ```

   Sign in with it, and the page asks you to choose your own (4 characters
   or more); the generated one then stops working and its file is removed.

6. **Add the printer.** Printers → Add a printer lists what the server sees.
   Press Add next to one, pick its driver (type the make or model to
   search) and keep "Share on the network" ticked. It then appears on phones
   and computers on the network. Repeat for each printer; network printers
   can be added by address.

   A device tagged "driverless" (most printers sold as AirPrint) is already
   on the network by itself, printing and scanning, and needs no adding.

7. **Scanners.** Nothing to set up: every scanner the server sees is shared
   as a network scanner, and "Open the scan page" scans from a browser.
   "Look for scanners" shows which ones the server sees.

8. **Scanning into Ledger** (the Auto sort module): "Look for scanners"
   also lists, under *Scanning into Ledger*, each scanner's address, such
   as `http://192.168.1.50:8090/eSCL` (and its tailnet address once
   Tailscale is up), with a Copy button. In Ledger an admin opens Auto sort
   → **Scan**, enters that address (or presses Find scanners there, when
   Ledger is on the same network), and then anyone scans from Ledger; each
   scan lands in its Inbox as a PDF.

## The admin page

Each section opens in one window beside the sidebar, its name in the
window's title bar. Settings is a row of tabs:

| Section | What it does |
|---|---|
| Printers | Add, remove, pause, share or stop sharing, set the default, print a test page, cancel waiting jobs. |
| Scanners | Lists the scanners and the address to enter in Ledger (or any AirScan app) for each; opens AirSane's scan page (port 8090). |
| Raven Compact | Appears when that scanner is connected: test scan and calibration. |
| USB devices | What the host passes in, and whether the container may use each device. "Rescan devices" after plugging something in. |
| Services | State and last log lines of each, and a restart button for the printing and scanning ones. |
| Tailscale | Whether the server is on your tailnet, and its address there. |
| Settings → Account | Changes this page's password. CUPS's own pages (user `admin`, port 631), for anything this page doesn't cover, [have their own](#two-passwords). |
| Settings → Appearance | Light or dark look (also the sidebar's Theme button). |
| Settings → Backups | Backups to the NAS: the backup folder, or an NFS export ([Backups](#backups)). |
| Settings → Updates | The installed version, and how to [update](#updates) from the Proxmox host (the sidebar's Updates link opens it). |

### Two passwords

The admin page has its own password, and so do CUPS's own pages (port 631,
user `admin`). At first both are the generated one. Changing the page's
password on the page changes only that one: setting CUPS's takes root, which the
page doesn't have. This makes a new one, for both, and prints it:

```sh
pct exec <ctid> -- printserver-admin reset-password
```

Signing in on the page with it asks you to choose your own again.

The user `admin` can't sign in over SSH: it is only for CUPS's pages. For a
shell, use `pct enter <ctid>` on the Proxmox host.

After 10 wrong passwords from one device (or 50 from all of them) in five
minutes, the page takes no more from it until those five minutes are over.

## HTTPS

The admin page is reached over HTTPS the same way as DMS, Ledger and
Devotion. Caddy listens on ports 80 and 443 and passes requests to the page,
which listens on `127.0.0.1:8080` only. Its certificate is signed by a
certificate authority (CA) that Caddy creates **in your container, at its
first start** (or, in a container from before this, when the update that
brings it is installed). No two containers share one and the template has
none. CUPS's own pages on port 631 and the scanner page on 8090 are not
behind Caddy and keep working as before.

Each device trusts this CA's root once:

1. **Read the fingerprint on the console.** It is above the login prompt and
   in the login message; `printserver-tls fingerprint` prints it
   (`pct exec <ctid> -- printserver-tls fingerprint` from the Proxmox host).
2. **Download the root** over plain http, on purpose:
   `http://<container address>/ca.crt`. It is the only thing port 80 serves;
   everything else is redirected to https.
3. **Compare its SHA-256 with the console's, then install it** as a trusted
   root: Windows (`certutil -hashfile printserver-root.crt SHA256`, then
   Install Certificate → Local Machine → Trusted Root Certification
   Authorities), macOS (`sudo security add-trusted-cert -d -r trustRoot -k
   /Library/Keychains/System.keychain printserver-root.crt`), Debian/Ubuntu
   (copy to `/usr/local/share/ca-certificates/` and run
   `update-ca-certificates`), iPhone (install the profile, then turn on full
   trust under Settings → General → About → Certificate Trust Settings),
   Android (Settings → Security → Install a certificate → CA certificate).
   Firefox has its own list (Settings → Certificates → Authorities → Import).
   DMS's `docs/https.md` has each step in more detail.

This root can sign a certificate for any name: keep the container to
yourself, and remove the root from a device you stop using it on.

**Names.** The certificate covers the container's hostname,
`<hostname>.lan` and its IP addresses; an address it gets later (a new DHCP
lease, Tailscale's `100.x`) is added when Caddy next starts. By hand:
`printserver-tls names`, `printserver-tls add-name NAME`,
`printserver-tls remove-name NAME` (kept in `TLS_NAMES` in
`/etc/printserver/printserver.env`).

Caddy's own admin interface is a socket only the `caddy` user can open
(`/run/caddy-printserver/admin.sock`), not its default `127.0.0.1:2019`, which
any program in the container could use to rewrite its configuration.

Caddy renews the certificates by itself (the root lasts 10 years). Backups
never hold the CA's key, so a container rebuilt from the template has a new
root to trust again. `bind: permission denied` in `journalctl -u caddy`
means the container needs nesting (`pct set <ctid> --features nesting=1`).

**The update that brings this** installs Caddy (the Caddy project's own package, pinned to 2.11.9; if that fails,
nothing changes) and swaps the page's old self-made certificate for the
container's CA; the address stays `https://<container address>/`.

## Raven Compact scanner

The Raven Compact (shown by `lsusb` as `0638:3200 Avision, Inc. Compact_WiFi`)
works **over USB with its own Wi-Fi switched off**. The server carries a
rebuilt scanner driver for it (see `deploy/raven/`), so once it is plugged
in it is shared on the network like any other scanner.

1. On the Proxmox host, run (or re-run) `sh /root/pve-printserver-setup.sh <ctid>`
   from this release: it opens the scanner to the container and stops the
   host's printer driver from holding it. Unplug the scanner and plug it in
   again.
2. On the admin page press "Rescan devices". A **Raven Compact** section
   appears, and "Test scan" shows what a scan looks like now.
3. **Calibrate it** in that section. The scanner reads darker and pinker
   toward the edges and puts coloured fringes around black text, and it has
   no calibration of its own, so the driver corrects scans with two
   profiles the page makes:

   | Calibration | You feed | Fixes |
   |---|---|---|
   | Brightness and colour balance | one clean, plain white sheet, four times | dark or pink edges, a colour tint |
   | Colour fringes | one page of black text or lines, once per resolution | coloured edges on text |

   Each scan is one press of a button, because the scanner takes one sheet
   at a time. The page refuses a sheet that is not blank, or a text page
   with too little on it, and the corrections then apply to every scan.

Double-sided scanning is not available yet: the scanner does not tell the
driver it has a second sensor. The driver has a switch for trying it out
(`RAVEN_DUPLEX`, see `deploy/raven/build-sane-avision.sh`).

Scanning over the scanner's Wi-Fi does not work: its network side speaks a
format nobody has documented.

## Updates

Updates come from this repository's GitHub releases, and only when you
install one, from the Proxmox host:

```sh
sh pve-template.sh update <ctid>
```

It installs the newest release, or says the container is up to date, and
then checks that the backups on the NAS are still usable. Run it once for a new
container too: the template may be months old. Nothing inside the container
can start an update: the admin page has no button for it, and there is no
timer. The page shows the installed version (Settings → Updates).
`pct exec <ctid> -- printserver-update check` only looks.

(Get `pve-template.sh` again from this release, as under [Install](#install),
if yours has no `update`.)

**A private repository** needs a read-only GitHub token: a fine-grained one
with **Contents: Read-only** on this repository only.
`sh pve-template.sh token <ctid>` saves it in `/etc/printserver/github-token`
(root, 0600), where only the updater reads it, and it is sent to
`api.github.com` only. When it expires the update says GitHub refused it: save
a new one the same way.

An update replaces the admin page, the scripts, the service files and the
scanner drivers (the Raven Compact driver, AirSane). Before it does, it backs
up `/etc/cups`, `/etc/printserver` and the admin page's files into
`/var/cache/printserver-update/backup-before-<version>.tar.gz` (and to the NAS,
if backups are set up) and keeps a copy of the installed programs; if the new
admin page doesn't start, the copy is put back and the update says so. It does
not touch your printers, and it does not update Debian's packages (CUPS,
Tailscale): for those, `apt update && apt upgrade` in the container.

A container made from v0.0.0 has no admin page or updater; the release
notes have the one command that adds them.

### The update that takes root away from the admin page

Up to v0.7.0 the admin page and the backup ran as root. The first release
after it moves them to their own user, `printserver` (990:990), by itself:

- It makes the user and moves the password, API tokens and backup settings to
  `/var/lib/printserver/admin`. Printers, password, tokens and outside sign-in
  stay as they are. It is safe to run twice.
- v0.7.0 can install it, with its **Check now** button or
  `sh pve-template.sh update <ctid>` from this release. **If automatic updates
  are on in v0.7.0, it installs itself the next night**: switch them off first if you
  want to choose the moment.
- The old files stay where they were until the next update, so that the old
  version works if it has to be put back.
- It stops before changing anything if the container already uses the id 990
  for something else.
- If the new admin page doesn't start, v0.7.0 is put back. Its **Check now**
  button then does nothing until the container restarts; the host command works
  right away.
- **Backups on the NAS**: pass the folder in again once, after the update
  (`pve-template.sh update` says so and prints the command):
  `sh pve-template.sh backup <ctid> <the NAS folder>` on the Proxmox host, then
  `pct reboot <ctid>`. The NAS then sees only the Proxmox host. Every step:
  [moving an existing container](docs/backup-folder.md#moving-an-existing-container-to-this-setup).
- The admin page's password and the one of CUPS's own pages are separate from
  then on ([Two passwords](#two-passwords)).

## Backups

**The way to set them up:** on the Proxmox host, pass a folder on the NAS
into the container at `/backup`, and the print server writes its backups
straight into it as plain files:

```sh
mkdir /mnt/pve/nas/printserv-server                        # a folder for this server on the mounted share
sh printserver-pve.sh backup <ctid> /mnt/pve/nas/printserv-server   # this repository's deploy/pve-template.sh
pct reboot <ctid>
```

Step by step, from the NAS's share to a restore:
[docs/backup-folder.md](docs/backup-folder.md). While the folder is mounted
it is used, and the NFS export below is not.

**The older way, still there:** **Settings → Backups** on the admin page backs up the
printer setup to a folder on your NAS every night (around 02:00) and before
each update, as Ledger does. Fill in the NAS's address, the export path (e.g.
`/mnt/tank/backups`), a folder inside it, and the user and group ids the
files are written as; press **Test**, then **Save**. **Back up now** makes one
at once. The page lists the newest backups on the export, each a folder
`printserver-<date>_<time><zone>` holding `printserver-config.tar.gz`; older
ones than the days to keep are removed.

- What is in it: `/etc/cups` (the printers, their drivers/PPDs,
  `cupsd.conf`), `/etc/printserver` and the Raven Compact's calibration
  (`/etc/sane.d/raven-compact-*.txt`), and the admin page's API tokens and MCP tool switches. Not in it: the admin password's hash
  and CUPS's TLS key, which belong to one container. A restored server keeps
  its own password.
- Nothing is mounted: the server speaks NFSv4.2 itself (TCP 2049), from a
  reserved port, so it works in an unprivileged container and the NAS can
  leave **Allow non-root mount** off. NFS has no password: limit the export
  to this container's address, and give it a **Mapall** user of its own.
- The page only saves the settings (`/var/lib/printserver/admin/backup.json`)
  and asks (`/var/lib/printserver/backup-config/run-now`); the backup itself is
  `printserver-backup.service`, started by `printserver-backup.path` and
  `printserver-backup.timer`. It runs as the user `printserver` (990:990) and
  writes the files; `printserver-backup-collect.service`, the same user, first
  gathers the settings that are root's. Its log: `journalctl -u printserver-backup`. By hand:
  `pct exec <ctid> -- printserver-backup now`.

**Restoring:** press **Download** beside a backup, then on the Proxmox host:

```sh
pct push <ctid> printserver-….tar.gz /root/backup.tar.gz
pct exec <ctid> -- printserver-backup restore /root/backup.tar.gz
```

It doesn't trust the file: it puts back the printers, their PPDs,
`cupsd.conf`, outside access, the API tokens and the calibration, and names
what it left alone (such as `cups-files.conf` and `update-repo`, which decide
what root runs, and the names on the certificate: `printserver-tls add-name`).
A file with a link, a device or a path outside the setup is refused whole.
Then it restarts CUPS and the scanners.

## Tailscale

On the Proxmox host:

```sh
curl -fsSLO https://raw.githubusercontent.com/mastifdogo/claudeskills/main/plugin/skills/proxmox-lxc-template/assets/pve-tailscale.sh
sh pve-tailscale.sh <ctid>
```

It restarts the container once (to pass `/dev/net/tun` in), installs Tailscale,
shows a link to sign in with, and adds the container's Tailscale address and name
to the certificate. Without a number it lists this host's containers and which
have Tailscale.

Or, inside the container (`pct enter <ctid>`), `tailscale up`,
and open the link it prints. Then, from any device on your tailnet:

- admin page: `https://printserver.<your-tailnet>.ts.net/`, after
  `printserver-tls add-name printserver.<your-tailnet>.ts.net` (the
  certificate covers only the names it lists; see [HTTPS](#https))
- printers: add one on a computer as `ipp://printserver.<your-tailnet>.ts.net:631/printers/<queue name>`
- scanner: `http://printserver.<your-tailnet>.ts.net:8090/`

Automatic discovery (Bonjour/mDNS) does not cross a tailnet: devices on the
LAN find the printer by themselves, devices on the tailnet add it by that
address. iPhones and iPads can only print to printers they discover, so
from the tailnet they can't add it; computers can.

If `tailscale up` says the service isn't running, the host hasn't passed in
`/dev/net/tun`: run step 3 and `pct reboot <ctid>`.

## Outside access through the VPS (Pocket ID)

Only if the admin page is also reached from the internet: a public VPS runs Caddy
with oauth2-proxy signing in through Pocket ID, and sends requests home
through a WireGuard tunnel to a gateway container on the LAN. Every such
request reaches the admin page from the gateway's LAN address, so the admin page checks the
sign-in again itself: a request from that address needs a valid Pocket ID
ID token in `Authorization: Bearer` (signature against Pocket ID's keys,
issuer, audience, expiry, and the user in the print server's group), or it gets 401
(no or bad token), 403 (not in the group) or 503 (Pocket ID can't be
reached). Nothing is ever let through unchecked, whatever the VPS's Caddy
does. The page's own password still follows. Printing and scanning (CUPS on port 631, AirSane) aren't published this way: only the admin page is. The rest of the LAN is not affected.

The settings are a file written from the Proxmox host, never from a web
page, so a stolen web session can't turn the check off. Write it **before**
adding the admin page to the VPS's Caddyfile:

```sh
cat > outside-auth.conf <<'CONF'
GATEWAY_IP=192.168.1.40              # the gateway container's fixed LAN address
ISSUER=https://id.example.com        # Pocket ID
AUDIENCE=<oauth2-proxy's client ID in Pocket ID>
GROUP=printserver                         # Pocket ID group allowed in
# JWKS_URL=...  only if Pocket ID's jwks_uri isn't ISSUER/.well-known/jwks.json
CONF
pct exec <ctid> -- sh -c 'install -m 0640 -o root -g printserver /dev/stdin /etc/printserver/outside-auth.conf && systemctl restart printserver-admin' < outside-auth.conf
```

The Tailscale page shows "Outside access: checked through Pocket ID" with the gateway
and group, or "not published" when there is no file. A file with a setting
missing or wrong stops the admin page from starting (`journalctl -u printserver-admin` names it)
rather than leaving it unchecked. To stop publishing, remove the VPS's
Caddyfile entry first, then `pct exec <ctid> -- sh -c 'rm /etc/printserver/outside-auth.conf && systemctl restart printserver-admin'`.
Updates and backups leave the file alone.

On the VPS: oauth2-proxy with `--set-authorization-header=true`, scope
`openid email profile groups`, and `--cookie-refresh` shorter than Pocket
ID's ID token lifetime; Caddy's `forward_auth` with
`copy_headers Authorization`; and `reverse_proxy https://<container-ip>`
trusting the container's root (`/ca.crt`, copied to the VPS) with
`tls_trust_pool file ...`, never `tls_insecure_skip_verify`.

Check from the gateway container: `curl --cacert root.crt -i https://<printserver-ip>/`
gives 401, and so does adding `-H 'X-Forwarded-For: 10.0.0.9'`. From
another LAN machine the page opens as before.

## Claude, through the home lab's MCP server

The home lab's MCP server (mastifdogo/mcp-server) can give Claude **read-only**
access to the print server: the printers and their queues, scanners, the
services and their logs, and the backups. Connect it from the Proxmox host:

```sh
sh pve-template.sh connect <mcp-ctid> <printserver-ctid> printserver-admin
```

That runs `printserver-admin mcp-connection` in this container. It
makes the API token `mcp-server` and prints the connection file (format
`mcp-connection/1`: the first address on the certificate, from
`printserver-tls url`, the token and this container's root certificate).
Running it again makes a new token and the old one stops working.
Pass `--url https://<name>` if the MCP server reaches it by another name.

**Settings → MCP tools** on the admin page switches each tool on or off. The
switches are only here: the MCP server asks the print server for the list
(`/api/mcp-tools`) every minute, so a tool switched off is gone for Claude
within about a minute (up to ten if the MCP server can't reach the print
server). They are kept in `/var/lib/printserver/admin/mcp-tools-off.json`, and
backups carry them. This needs MCP server 0.7.0 or newer. If the print server
was connected before it had these switches, run `connect` once more: until then
the MCP server keeps using the tools in the file it has, whatever the switches
say.

The token (`Authorization: Bearer pst_...`) reads only `/api/me`,
`/api/state`, `/api/scanners`, `/api/logs`, `/api/backup/list` and
`/api/mcp-tools`; anything else, and every change, is refused. Only a hash of it is kept, in
`/var/lib/printserver/admin/api-tokens.json` (the admin page only).

## When something doesn't show up

The admin page's "USB devices" and "Services" sections first, or
`pct exec <ctid> -- printserver-status`. Then:

| You see | Do |
|---|---|
| "/dev/bus/usb is missing" | Step 3, then `pct reboot <ctid>`. |
| "… is not writable here" | The host's udev rule didn't match the device. Re-run the setup script with the device's vendor id, then unplug and replug it. |
| The printer is listed by `lsusb` but not under "Printers CUPS can add" | On the host, the kernel's own printer driver may be holding it: `echo blacklist usblp > /etc/modprobe.d/no-usblp.conf && rmmod usblp`, then replug. |
| Plugged in after the container started and nothing changed | "Rescan devices" on the admin page (a container gets no plug-in events). |
| A service isn't `active` | `pct exec <ctid> -- journalctl -u <service> -n 50`. A `226/NAMESPACE` error means nesting is off (step 2). |
| The container won't start: "Failed to run autodev hooks" | It has a Proxmox Device Passthrough entry for the same USB device. Remove it (`pct set <ctid> --delete dev0`); the setup script passes every USB device in already. |
| Console goes back to `login:` | The root password is the one typed in Create CT; `pct enter <ctid>` then `passwd` sets one. (The admin page's password is a different one: see step 5.) |
| 502 after updating from v0.5.0 or older, and the version is still the old one | The old updater couldn't see that v0.6.0 to v0.8.5 had started, and put the old version back while Caddy kept its ports. Newer releases answer it: `sh pve-template.sh update <ctid>` again. |
| An update failed | It says why; the version before is still running. `pct exec <ctid> -- journalctl -u printserver-admin -n 50` has more. The container needs to reach github.com. |
| The admin page doesn't start: "Permission denied" for `outside-auth.conf` | The file was written for root only: `pct exec <ctid> -- sh -c 'chgrp printserver /etc/printserver/outside-auth.conf && chmod 0640 /etc/printserver/outside-auth.conf && systemctl restart printserver-admin'`. |
| The page can't add or change printers after an update | `cupsd.conf` was changed by hand in a way the update couldn't add the page's user to. Compare it with `/etc/cups/cupsd.conf.printserver-new`. |

## Building it yourself

```sh
apt install mmdebstrap zstd git curl gpg
make test
make release VERSION=v1.0.0
sudo deploy/lxc-template/build-lxc-template.sh --release dist/printserver-v1.0.0.tar.gz
python3 deploy/lxc-template/check-template.py dist/debian-13-printserver_v1.0.0_amd64.tar.zst
sudo deploy/lxc-template/test-firstboot.sh dist/debian-13-printserver_v1.0.0_amd64.tar.zst v1.0.0
```

The last line tries first boot and the admin page inside the image (not a
booted container).

## Releasing

`.github/workflows/ci.yml` runs the tests and builds and checks the template
on every push; release only a commit it passed for.
`.github/workflows/release.yml` publishes a release: Actions → Release → Run
workflow on `main` with a tag such as `v1.0.1`, or push a branch named
`release/v1.0.1` (`release-template/v1.0.1` to rebuild the template too)
pointing at a commit on `main`; the workflow deletes that branch afterwards.

- A fix raises the last number (`v0.3.0 → v0.3.1`), a feature the middle one
  (`v0.3.1 → v0.4.0`).
- Raising the middle (or first) number also rebuilds the template and puts
  it in the fixed `lxc-template` release; a fix that changes the image
  itself ticks "Rebuild the LXC template" instead.
- A suffix (`v0.4.0-rc.1`) makes a pre-release, which servers don't install.
- Running it again for the same tag replaces the release's files.

The container holds nothing worth backing up except the printer setup, which
[Backups](#backups) saves to an NFS export; SSH keys, the TLS key and the
admin password are made by each container at its first boot.

The admin page (`app/`) is Python's standard library and plain JavaScript,
with nothing to install or build. It is meant for a home or office network and
a tailnet, not the open internet.

## What runs as root

The admin page and the backup run as the user `printserver` (990:990). CUPS
lets that user manage printers and jobs (`cupsd.conf`), not change CUPS's own
settings. The page reads `/etc/printserver/outside-auth.conf` and can't write it.

No part of a backup runs as root either. `printserver-backup-collect.service`
copies `/etc/cups` and `/etc/printserver`, which are root's, as the user
`printserver` with one capability, reading any file. It takes no input and
can't see `/backup` or the network, and the backup that can hasn't got the
capability.

This still runs as root in the container, and why:

| What | Why |
|---|---|
| `printserver-restart@.service` | "Restart" and "Rescan devices". The page creates an empty file with a fixed name, and systemd restarts that one service: CUPS, Avahi, AirSane or ipp-usb, nothing else. It has no capabilities and never reads the file. |
| `printserver-update`, `printserver-backup restore`, `printserver-admin reset-password`, `printserver-tls` | Only when you run them from the Proxmox host. They give root up before they touch the page's files. |
| `printserver-tls sync` | Before Caddy starts: adds a new address of the container to the certificate. |
| `printserver-firstboot` | Once per container: host keys, the CUPS login, the certificate authority. |
| CUPS (`cupsd`), Tailscale, `sshd` | Debian's and Tailscale's own services. CUPS runs its filters and most of its backends as `lp`. |
| `ipp-usb-standalone` | As Debian runs it: it opens USB devices and keeps its state in root's folders. |

Caddy, Avahi and AirSane run as users of their own. `systemd-analyze security`
(lower is better), v0.7.0 and now:

| Unit | Before | After |
|---|---|---|
| `printserver-admin.service` | 9.4 | 1.8 |
| `printserver-backup.service` | 9.4 | 1.5 |
| `printserver-backup-collect.service` | – | 0.6 |
| `printserver-restart@.service` | – | 0.9 |
| `ipp-usb-standalone.service` | 9.4 | 6.2 |
| `printserver-update.service` | 9.4 | removed |

The page and the backup keep one capability, opening a port below 1024,
because a NAS expects that of the older NFS export. It goes when the export's
code goes.
