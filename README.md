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

5. **Add the printer.** Open `https://<container address>:631/` (the browser
   warns about the certificate the container made for itself) →
   Administration → Add Printer. The login is `admin` and the password in
   `/root/printserver-admin-password` (`pct exec <ctid> -- cat /root/printserver-admin-password`).
   Pick the USB printer, keep "Share This Printer" ticked, and choose its
   driver. The printer then appears on phones and computers on the network.

   If `printserver-status` shows the device under "ipp-usb" or as
   `ipp://…localhost:60000`, it is a driverless device and is already on
   the network: you can skip this step.

6. **Scanner.** Nothing to set up. It appears as a network scanner on the
   LAN, and `http://<container address>:8090/` scans from a browser.

## Tailscale

Inside the container (`pct enter <ctid>`):

```sh
tailscale up
```

and open the link it prints. Then, from any device on your tailnet:

- printers: `https://printserver.<your-tailnet>.ts.net:631/`; add one on a
  computer as `ipp://printserver.<your-tailnet>.ts.net:631/printers/<queue name>`
- scanner: `http://printserver.<your-tailnet>.ts.net:8090/`

Automatic discovery (Bonjour/mDNS) does not cross a tailnet: devices on the
LAN find the printer by themselves, devices on the tailnet add it by that
address. iPhones and iPads can only print to printers they discover, so
from the tailnet they can't add it; computers can.

If `tailscale up` says the service isn't running, the host hasn't passed in
`/dev/net/tun`: run step 3 and `pct reboot <ctid>`.

## When something doesn't show up

`pct exec <ctid> -- printserver-status` first. Then:

| You see | Do |
|---|---|
| "/dev/bus/usb is missing" | Step 3, then `pct reboot <ctid>`. |
| "… is not writable here" | The host's udev rule didn't match the device. Re-run the setup script with the device's vendor id, then unplug and replug it. |
| The printer is listed by `lsusb` but not under "Printers CUPS can add" | On the host, the kernel's own printer driver may be holding it: `echo blacklist usblp > /etc/modprobe.d/no-usblp.conf && rmmod usblp`, then replug. |
| Plugged in after the container started and nothing changed | `pct exec <ctid> -- systemctl restart ipp-usb-standalone airsaned cups` (a container gets no plug-in events). |
| A service isn't `active` | `pct exec <ctid> -- journalctl -u <service> -n 50`. A `226/NAMESPACE` error means nesting is off (step 2). |
| Console goes back to `login:` | The root password is the one typed in Create CT; `pct enter <ctid>` then `passwd` sets one. |

## Building it yourself

```sh
apt install mmdebstrap zstd git curl
sudo deploy/lxc-template/build-lxc-template.sh --version v1.0.0
python3 deploy/lxc-template/check-template.py dist/debian-13-printserver_v1.0.0_amd64.tar.zst
```

Releases are built by `.github/workflows/release.yml`: Actions → Release →
Run workflow → a tag such as `v1.0.1`.

The container holds nothing worth backing up except the printer queues in
`/etc/cups`; SSH keys, the TLS key and the admin password are made by each
container at its first boot.
