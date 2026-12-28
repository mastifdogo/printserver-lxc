# Passing the backup folder in

The print server writes its backups to **/backup**. That is a folder on your NAS which the
Proxmox host mounts and passes into the container. The container never talks to
the NAS: to the print server, /backup is an ordinary folder.

```
NAS share            Proxmox host                   container
backups/printserv-server  →  /mnt/pve/nas/printserv-server  →  /backup
```

One share serves every server, with one folder in it for each. A container sees
only its own folder. The NAS sees one user, Proxmox, never the container's user
ids, so a process that broke out of a container has no rights on the share.

**The short version**, when the share is already mounted on the host (steps 3 to
5 below; `<ctid>` is the container's number in Proxmox):

```sh
mkdir /mnt/pve/nas/printserv-server
sh printserver-pve.sh backup <ctid> /mnt/pve/nas/printserv-server
pct reboot <ctid>
```

Each backup is a folder named with its date and time, e.g.
`printserver-2026-12-19_02-30-00-0600/`, holding one file,
`printserver-config.tar.gz`: the printers and their drivers, CUPS's
settings, the admin page's settings and the Raven Compact's calibration.
Not the admin password: a restored server keeps its own.

The backup is written by the container's user `printserver` (uid 990), not by
root: nothing that runs as root writes to `/backup`.

## What you need

- A NAS that shares a folder over NFS (TrueNAS, Synology, QNAP, Unraid, a Linux
  server).
- The Proxmox host's root shell (**pve → Shell** in the Proxmox web page).
  Every command below is typed there, not in the container.
- The container's number, `<ctid>` below. `pct list` shows it.

## 1. On the NAS: one share for all your servers

Do this once. Skip it if the share is already there.

1. Make a user for Proxmox, e.g. `proxmox` with user and group id `3500`
   (TrueNAS: **Credentials → Local Users → Add**). Any id below 100000 will do;
   higher ones are the containers' own.
2. Make a dataset or folder for backups, e.g. `tank/backups`, and let that user
   own it.
3. Share it over NFS (TrueNAS: **Shares → NFS → Add**, path
   `/mnt/tank/backups`), and allow only the Proxmox host's IP address
   (**Hosts**).
4. In the share's **Advanced Options**, set **Maproot User** and **Maproot
   Group** to that user, and leave **Mapall** empty. The NAS then takes
   Proxmox's root for that user, and nobody gets root on the share. (Plain
   Linux: `root_squash,anonuid=3500,anongid=3500`.)
5. Recommended: a periodic snapshot task on the dataset (TrueNAS: **Data
   Protection → Periodic Snapshot Tasks**), so a deleted backup can be got back.

## 2. On the Proxmox host: mount the share

Do this once. Skip it if the share is already under **Storage**.

1. **Datacenter → Storage → Add → NFS.**
2. ID: `nas`. Server: the NAS's address. Export: pick `/mnt/tank/backups`.
   Content: any one (Proxmox needs one ticked).
3. **Add.** The share is now at `/mnt/pve/nas`. With another ID, use that name
   wherever this guide says `nas`.

## 3. On the Proxmox host: get the script

```sh
read -rs GITHUB_TOKEN && export GITHUB_TOKEN     # paste the token, then Enter
curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
  -o printserver-pve.sh https://api.github.com/repos/mastifdogo/printserver-lxc/contents/deploy/pve-template.sh
```

The token is a read-only GitHub token for this repository. While the repository
is public you can leave out the first line and the `Authorization` header.

Every app's script is called `pve-template.sh`, so this one is saved as
`printserver-pve.sh`. For passing folders in (`backup` and `share`) the scripts of
Ledger, DMS, the wiki, the devotion server and the print server do the same, so
one of them is enough for all five containers. `download`, `token` and `update`
need the app's own.

## 4. Make the folder and pass it in

```sh
mkdir /mnt/pve/nas/printserv-server
sh printserver-pve.sh backup <ctid> /mnt/pve/nas/printserv-server
pct reboot <ctid>
```

Make the folder here, from the host, not on the NAS: it then belongs to the
right user from the start and needs no `chown`. Don't use a TrueNAS dataset of
its own for it, because a dataset inside a shared one shows up empty on the host.

The script does the rest, and changes nothing if the NAS refuses the host:

- It installs `bindfs` (a small Debian package) the first time.
- It sets up a service, `nas-share-<ctid>-backup`, which shows the folder to the
  container as the print server's own while writing to the NAS as the host. It starts
  with the host, before the containers.
- It checks that a write arrives, and adds the mount point
  (`mpN: /run/nas-share/<ctid>-backup,mp=/backup`). You can see it under the
  container's **Resources**.

Proxmox's own backups of the container (vzdump) leave this folder out.

**More than one Proxmox node:** the service is on the node you ran this on.
After moving the container to another node, run it there too.

## 5. Check it

```sh
pct exec <ctid> -- findmnt /backup
pct exec <ctid> -- runuser -u printserver -- sh -c 'touch /backup/.test && rm /backup/.test' && echo writable
```

The first prints one line, the second prints `writable`.

On the admin page, open **Settings → Backups**. It shows the backup folder (the
NFS export fields are hidden while the folder is there). Press **Test**, then
**Back up now**, and look at the folder on the host:

```sh
ls /mnt/pve/nas/printserv-server
```

The backup (`printserver-2026-12-19_02-30-00-0600/`) is directly in that folder.

## Coming from v0.7.0 or older

Those wrote the backups as the container's root, and the folder was passed in
directly, so the NAS saw the container's user ids. After the update, follow
the next section once. `sh pve-template.sh update <ctid>` says so too if it is
still needed.

## Moving an existing container to this setup

- **It backs up to an NFS export, or has no backups:** do steps 3 to 5.
- **Its folder was passed in directly:** `pct config <ctid> | grep mp=/backup`
  shows `/mnt/pve/...` and not `/run/nas-share/...`. Do steps 3 to 5 with a
  **new** folder; the script replaces the old mount point. Check number 4 of
  step 1 first. The older backups stay in the old folder on the NAS.
- **Its backups are in a folder inside the folder** (`printserv-server/printserver`):
  older versions made one. Newer ones write straight into the folder you passed
  in, and neither list nor remove what is in the old one. After
  updating, move the backups up, on the host:

  ```sh
  cd /mnt/pve/nas/printserv-server
  mv printserver/* . && rmdir printserver
  ```

## How it behaves

- While /backup is mounted, backups go there: every night, when you press
  **Back up now**, and before each update. The NFS export settings aren't
  used (they come back if the mount is removed).
  **Keep for (days)** still applies.
- Backups go straight into the folder you passed in. No other folder is made
  in it.
- A backup is written to a hidden `.…tmp` folder and renamed when
  complete, so a half-written one never looks good.
- **/backup must be a mount.** An empty `/backup` folder on the container's
  own disk is ignored, so a missing mount never fills the container with
  "backups" that would be lost with it.
- **You can't see the backups from your desktop (SMB):** the folder is closed
  to everyone but its owner and group. On the NAS, add your own user to the
  group of the Maproot user, and sign in to the share again. Backups made
  through a mount from before 28 December 2026 may stay unreadable: run
  `pve-template.sh backup` again with the current script, then `pct reboot`.
- **The NAS is off or unreachable:** the backup fails and says so (it never
  falls back to writing somewhere else). It works again on its own once the
  NAS is back; if the folder stays empty, `pct reboot <ctid>`.
- **"Transport endpoint is not connected":** the host's mount of the folder
  stopped. On the Proxmox host: `systemctl restart nas-share-<ctid>-backup`,
  then `pct reboot <ctid>`.

## Restore

1. **Settings → Backups**: press **Download** beside the backup you want
   (or copy `printserver-config.tar.gz` straight from the NAS folder).
2. Put it in the container: `pct push <ctid> printserver-config.tar.gz /root/backup.tar.gz`
3. In the container, as root: `printserver-backup restore /root/backup.tar.gz`.
   CUPS and the scanners restart with the restored setup.

## Troubleshooting

| What you see | Why, and what to do |
|---|---|
| *Permission denied* | Run step 4 again on the host: it checks each part and says which one is wrong (usually the host itself isn't let in: step 1, number 4). |
| *Permission denied* on the host, and `ls -ld` on the folder shows `d---rwx---` | A TrueNAS ACL left the owner without rights: `chmod u+rwx /mnt/pve/nas/printserv-server` on the host, or give `owner@` Full Control in the dataset's ACL. |
| The folder is empty on the host but not on the NAS | It is a dataset of its own, which NFS doesn't show inside another share. Make an ordinary folder from the host (step 4). |
| `findmnt /backup` prints nothing | The mount point is missing or the container wasn't restarted: `pct config <ctid> \| grep /backup`, then `pct reboot <ctid>`. |
| The container won't start after adding it | The NAS wasn't there when the host started, so the folder isn't either: check `ls /mnt/pve/nas`, then `systemctl restart nas-share-<ctid>-backup` on the host. |
| *Transport endpoint is not connected* | The service on the host stopped: `systemctl restart nas-share-<ctid>-backup`, then `pct reboot <ctid>`. |
| *Read-only file system* | The mount point has `ro=1`: `pct set <ctid> -mpN /run/nas-share/<ctid>-backup,mp=/backup` without it. |
| *Stale file handle* | The NAS share was recreated: on the host, disable and enable the `nas` storage (or reboot the host), then `pct reboot <ctid>`. |

## Moving or removing it

```sh
pct config <ctid> | grep mp=/backup     # which mpN it is
pct set <ctid> -delete mpN
pct reboot <ctid>
systemctl disable --now nas-share-<ctid>-backup
rm /etc/systemd/system/nas-share-<ctid>-backup.service
```

To use another folder, run step 4 again with it. The backups already on the NAS
stay where they are.
