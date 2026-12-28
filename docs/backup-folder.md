# Backups to the NAS: the backup folder

The print server writes its backups to **/backup**, a folder on your NAS that the
Proxmox host mounts and passes into the container. The container itself
never talks to the NAS and needs no special rights: to the print server, /backup is
just a folder.

```
NAS (NFS export)  ──NFS──▶  Proxmox host  ──passed in──▶  container
  backups/printserver      /mnt/pve/nas/printserver          /backup
```

The container's user ids stay out of it: the NAS sees every file written by
the Proxmox host, and inside the container the same files belong to the print server's
user. So the NAS lets in one user, Proxmox, and a process that broke out
of a container has no rights on the share.

Each backup is a folder named with its date and time, e.g.
`printserver-2026-12-19_02-30-00-0600/`, holding one file,
`printserver-config.tar.gz`: the printers and their drivers, CUPS's
settings, the admin page's settings and the Raven Compact's calibration.
Not the admin password: a restored server keeps its own.

The backup is written by the container's user `printserver` (uid 990), not by
root: nothing that runs as root writes to `/backup`.

## Coming from v0.7.0 or older

Those wrote the backups as the container's root, and the folder was passed in
directly, so the NAS saw the container's user ids. After the update, follow
the next section once. `sh pve-template.sh update <ctid>` says so too if it is
still needed.

## Moving an existing container to this setup

For a container whose folder was passed in the old way:
`pct config <ctid> | grep mp=` shows `/mnt/pve/...` in front of
`,mp=/backup`, not `/run/nas-share/...`. (A new container: start at step 1
below instead.) Do these in one go: between 1 and 4, backups may be refused.

1. **On the NAS, once for all your servers:** set the share's **Maproot User
   and Group** to a NAS user that may write in the share, and empty
   **Mapall**. That user's id must be below 100000. No `chown` is needed on
   the NAS: step 3 makes a new folder, which belongs to that user from the
   start.
2. **On the Proxmox host, get the current script** (older copies do it the
   old way). The token is a read-only GitHub token for this repository (not
   needed while it is public: leave out the first line and that header):

   ```sh
   read -rs GITHUB_TOKEN && export GITHUB_TOKEN     # paste the token, then Enter
   curl -fsSL -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github.raw" \
     -o printserver-pve.sh https://api.github.com/repos/mastifdogo/printserver-lxc/contents/deploy/pve-template.sh
   ```

   Every app's script is called `pve-template.sh`, so it is saved here as
   `printserver-pve.sh`: another app's script under the same name won't do.

3. **Make a new folder and pass it in.** It replaces the old mount point, and
   changes nothing if the NAS refuses the host:

   ```sh
   mkdir /mnt/pve/nas/printserver-backup
   sh printserver-pve.sh backup <ctid> /mnt/pve/nas/printserver-backup
   ```

   The older backups stay in the old folder on the NAS. Wherever the steps
   below say `/mnt/pve/nas/printserver`, read `/mnt/pve/nas/printserver-backup`.

4. **Restart the container:** `pct reboot <ctid>`
5. **Check it** (step 5 below).

## What you need

- A NAS that shares a folder over NFS (TrueNAS, Synology, QNAP, Unraid, a
  Linux server).
- The Proxmox host's root shell, and this repository's
  `deploy/pve-template.sh` on it (see the README's installation section).
- The container's ID (`<ctid>` below): the number Proxmox shows beside it.

## 1. On the NAS: a folder for backups

Do this once for all your servers.

1. Make a dataset or folder for backups, e.g. `tank/backups` (TrueNAS:
   **Datasets → Add Dataset**).
2. Share it over NFS (TrueNAS: **Shares → NFS → Add**, path
   `/mnt/tank/backups`).
3. Limit the share to the Proxmox host's IP address (TrueNAS: **Hosts** or
   **Networks** in the share's settings). Only the host mounts it; the
   containers never do.
4. Let the Proxmox host's root in, and nobody else. Set the share's
   **Maproot User/Group** to a NAS user that owns the dataset and whose id is
   below 100000 (ids above that are the containers' own on the host) (TrueNAS: the
   share's **Advanced Options**; plain Linux:
   `root_squash,anonuid=<uid>,anongid=<gid>`). That is the only user id to
   set, once for all your servers. Leave **Mapall** empty: it would let
   every user id in, the containers' too.
5. Recommended: a periodic snapshot task on the dataset (TrueNAS: **Data
   Protection → Periodic Snapshot Tasks**), so a backup deleted by mistake,
   or by a compromised server, can still be got back.

## 2. On the Proxmox host: mount the NAS

Do this once for all your servers.

1. **Datacenter → Storage → Add → NFS.**
2. ID: `nas` (the rest of this guide assumes `nas`), Server: the NAS's
   address, Export: pick `/mnt/tank/backups` from the list. Content: any
   (e.g. *VZDump backup file*; Proxmox needs one ticked, and you then also
   get a place for Proxmox's own container backups).
3. **Add.** The host now has it at `/mnt/pve/nas`. Check:
   ```sh
   ls /mnt/pve/nas
   ```

## 3. On the Proxmox host: a folder for the print server

```sh
mkdir -p /mnt/pve/nas/printserver
```

Nothing to `chown`: the folder belongs to whoever the NAS takes Proxmox for.
If `mkdir` says *Permission denied*, the host itself isn't let in: step 1,
number 4.

## 4. Pass the folder into the container

```sh
sh pve-template.sh backup <ctid> /mnt/pve/nas/printserver
pct reboot <ctid>
```

The first time, this installs `bindfs` (a small Debian package) on the host.
It then sets up a service, `nas-share-<ctid>-backup`, that shows the folder
to the container as belonging to the print server's user while writing to the NAS as the host, checks
that a write arrives that way, and adds the mount point
(`mpN: /run/nas-share/<ctid>-backup,mp=/backup`), which you can see under
the container's **Resources** in the Proxmox web page. The service starts
with the host, before the containers.

**Already passed in the old way** (`mpN: /mnt/pve/...,mp=/backup`)? See
[Moving an existing container](#moving-an-existing-container-to-this-setup).

**More than one Proxmox node:** the service is on the node you ran this on.
After moving the container to another node, run it there too.

Mount points like this are left out of Proxmox's own backups of the
container (vzdump), so the NAS isn't copied into itself.

## 5. Check it

```sh
pct exec <ctid> -- findmnt /backup
pct exec <ctid> -- runuser -u printserver -- sh -c 'touch /backup/.test && rm /backup/.test' && echo writable
```

Then on the admin page: **Settings → Backups** now shows the backup folder
(the NFS export fields are hidden while it is there). Press **Test**, then
**Back up now**, and check on the host:

```sh
ls /mnt/pve/nas/printserver/printserver
```

## How it behaves

- While /backup is mounted, backups go there: every night, when you press
  **Back up now**, and before each update. The NFS export settings aren't
  used (they come back if the mount is removed). **Folder inside it**
  (default `printserver`) and **Keep for (days)** still apply.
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

Then run step 4 again with the new folder. The backups already on the NAS
stay where they are.
