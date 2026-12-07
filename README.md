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
  scanners, the server's services and its updates.
- **Tailscale** is installed. After `tailscale up` the same server is
  reachable from your tailnet.

## Install

1. **Get the template.** In the Proxmox node's shell, with the tag of the
   latest [release](../../releases) (its notes have these lines ready to
   copy, with the checksum):

   ```sh
   cd /var/lib/vz/template/cache
   wget https://github.com/mastifdogo/printserver-lxc/releases/download/<tag>/debian-13-printserver_<tag>_amd64.tar.zst
   wget -P /root https://github.com/mastifdogo/printserver-lxc/releases/download/<tag>/pve-printserver-setup.sh
   ```

2. **Create the container.** Create CT → the template → **Unprivileged:
   yes** → a root password (this is the console password) → 1 core, 512 MB
   memory, 4 GB disk, DHCP. Then Options → Features → **Nesting: on**. Or in
   the node's shell:

   ```sh
   pct create <ctid> local:vztmpl/debian-13-printserver_<tag>_amd64.tar.zst \
     --hostname printserver --unprivileged 1 --features nesting=1 \
     --cores 1 --memory 512 --swap 256 --rootfs local-lvm:4 \
     --net0 name=eth0,bridge=vmbr0,ip=dhcp --password
   ```

3. **Pass the USB device and Tailscale's network device in.** A template
   can't carry this; it is set on the host, once. In the node's shell:

   ```sh
   sh /root/pve-printserver-setup.sh <ctid>
   pct start <ctid>
   ```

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

5. **Open the admin page**: `https://<container address>/` (the browser
   warns about the certificate the container made for itself). The password
   is in `/root/printserver-admin-password`:

   ```sh
   pct exec <ctid> -- cat /root/printserver-admin-password
   ```

   Change it at the bottom of the page; the file is then removed.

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

| Section | What it does |
|---|---|
| Printers | Add, remove, pause, share or stop sharing, set the default, print a test page, cancel waiting jobs. |
| Scanners | Lists the scanners and the address to enter in Ledger (or any AirScan app) for each; opens AirSane's scan page (port 8090). |
| Raven Compact | Appears when that scanner is connected: test scan and calibration. |
| USB devices | What the host passes in, and whether the container may use each device. "Rescan devices" after plugging something in. |
| Services | State, last log lines and a restart button for each. |
| Updates | The installed version, whether a newer one exists, and "Install update". |
| Admin password | Changes the password of this page and of CUPS's own pages (user `admin`, port 631), which still work for anything this page doesn't cover. |

Lost the password: `pct exec <ctid> -- printserver-admin reset-password`.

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

The server asks GitHub once a day whether a newer release exists and shows
it on the admin page. **Nothing is installed by itself**: an update is
installed when you press "Install update", or run

```sh
pct exec <ctid> -- printserver-update install
```

An update replaces the admin page, the scripts, the service files and the
Raven Compact scanner driver. It
does not touch your printers, and it does not update Debian's packages
(CUPS, Tailscale): for those, `apt update && apt upgrade` in the container.

A container made from v0.0.0 has no admin page or updater; the release
notes have the one command that adds them.

If the check says GitHub's request limit is used up, wait an hour, or put a
GitHub token in `/etc/printserver/printserver.env` (`GITHUB_TOKEN=...`).

## Tailscale

Inside the container (`pct enter <ctid>`):

```sh
tailscale up
```

and open the link it prints. Then, from any device on your tailnet:

- admin page: `https://printserver.<your-tailnet>.ts.net/`
- printers: add one on a computer as `ipp://printserver.<your-tailnet>.ts.net:631/printers/<queue name>`
- scanner: `http://printserver.<your-tailnet>.ts.net:8090/`

Automatic discovery (Bonjour/mDNS) does not cross a tailnet: devices on the
LAN find the printer by themselves, devices on the tailnet add it by that
address. iPhones and iPads can only print to printers they discover, so
from the tailnet they can't add it; computers can.

If `tailscale up` says the service isn't running, the host hasn't passed in
`/dev/net/tun`: run step 3 and `pct reboot <ctid>`.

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
| Console goes back to `login:` | The root password is the one typed in Create CT; `pct enter <ctid>` then `passwd` sets one. |

## Building it yourself

```sh
apt install mmdebstrap zstd git curl
make test
make release VERSION=v1.0.0
sudo deploy/lxc-template/build-lxc-template.sh --release dist/printserver-v1.0.0.tar.gz
python3 deploy/lxc-template/check-template.py dist/debian-13-printserver_v1.0.0_amd64.tar.zst
```

Releases are built by `.github/workflows/release.yml`: Actions → Release →
Run workflow → a tag such as `v1.0.1`.

The container holds nothing worth backing up except the printer queues in
`/etc/cups`; SSH keys, the TLS key and the admin password are made by each
container at its first boot.

The admin page (`app/`) is Python's standard library and plain JavaScript,
with nothing to install or build. It runs as root inside the container,
because adding printers, restarting services and installing updates need
that; it is meant for a home or office network and a tailnet, not the
open internet.
