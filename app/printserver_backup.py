#!/usr/bin/env python3
"""Backs up the printer setup to the NAS, as Ledger does: to the backup
folder the Proxmox host passes in at /backup (docs/backup-folder.md), or
else to an NFS export set on the admin page (Settings → Backups).

  printserver-backup                what printserver-backup.service runs: a backup when
                                    the admin page asks (backup-config/run-now) or when
                                    the nightly one is due, if an NFS export is set
  printserver-backup now            back up now, by hand
  printserver-backup restore FILE   put a downloaded backup (printserver-config.tar.gz)
                                    back, then restart CUPS and the scanners

Runs as root (printserver-backup.service): /etc/cups is root's. The admin page
only saves the settings (/etc/printserver/backup.json) and asks for a backup
by writing an empty backup-config/run-now, which printserver-backup.path
acts on. The result goes to backup-status/status.json for the page.

Each backup is a folder on the export, printserver-<date>_<time><zone>,
holding printserver-config.tar.gz: /etc/cups (printers, their PPDs,
cupsd.conf), /etc/printserver and the Raven Compact's calibration in
/etc/sane.d. Not in it: the admin page's password hash and CUPS's own TLS key,
which belong to one container; a restored container keeps its own password.
The backup folder is written as ordinary files (backup_folder.py); the export
over NFSv4.2 by nfs_client.py (nothing is mounted). While the backup folder
is mounted it is used and the export is not. Backups older than the days to
keep are removed.
"""
import datetime
import fcntl
import glob
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

from pathlib import Path

import backup_folder as bf
import nfs_client as nfs

ETC = os.environ.get("PRINTSERVER_ETC", "/etc/printserver")
STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
ROOT = os.environ.get("PRINTSERVER_ROOT", "/")  # what is backed up and restored; tests point it elsewhere
SETTINGS = os.path.join(ETC, "backup.json")
CONFIG_DIR = os.path.join(STATE, "backup-config")  # what the admin page asks for: run-now
STATUS_DIR = os.path.join(STATE, "backup-status")  # status.json, for the admin page
STATUS_FILE = os.path.join(STATUS_DIR, "status.json")
PREFIX = "printserver"
ARCHIVE = "printserver-config.tar.gz"
DAY = 20 * 3600  # "once a night", with room for the timer's random delay

# What a backup holds, relative to ROOT, and what it leaves out.
INCLUDE = ["etc/cups", "etc/printserver", "etc/sane.d/raven-compact-*.txt"]
EXCLUDE = ["etc/printserver/admin.hash", "etc/printserver/must-change-password", "etc/printserver/backup.json",
           "etc/printserver/github-token", "etc/printserver/github-token.new",
           "etc/cups/ssl"]
# What a restore may write: the same places, nothing else.
RESTORE_OK = ("etc/cups/", "etc/printserver/", "etc/sane.d/raven-compact-")


class BackupError(Exception):
    pass


NOT_SET = ("There is nowhere to back up to: pass a backup folder on the NAS in from the Proxmox host "
           "(sh pve-template.sh backup <ctid> <folder>), or set an NFS export (admin page → Settings → Backups).")


def log(msg):
    print("printserver-backup: %s" % msg, flush=True)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- settings ------------------------------------------------------------------------

FOLDER_DEFAULTS = {"directory": "printserver", "keep_days": 30}


def load_settings():
    """The settings as a dict, or None when there is nowhere to back up to.

    While the backup folder is mounted: its path as "folder" (found, never
    saved), with the saved folder inside it and days to keep. Otherwise the
    saved NFS export, if one is set."""
    try:
        with open(SETTINGS) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else None
    root = bf.mounted()
    if root is not None:
        out = dict(FOLDER_DEFAULTS)
        out.update({k: v for k, v in (data or {}).items() if k != "folder"})
        out["folder"] = str(root)
        return out
    return data if data and data.get("server") else None


def saved_settings():
    """What is saved in backup.json (the NFS export), without the backup folder."""
    try:
        with open(SETTINGS) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def keep_days(settings):
    k = settings.get("keep_days")
    return k if isinstance(k, int) and 1 <= k <= 3650 else 30


def where(settings):
    """Where backups go, for the page and messages."""
    if settings and settings.get("folder"):
        d = settings.get("directory") or ""
        return os.path.join(settings["folder"], d) if d else settings["folder"]
    if settings:
        t, errors = nfs.check_target(settings.get("server", ""), settings.get("export", ""), settings.get("directory", ""))
        return "" if errors else nfs.label(t)
    return ""


def target(settings):
    """A checked nfs.Target from settings, or BackupError naming what is wrong."""
    t, errors = nfs.check_target(settings.get("server", ""), settings.get("export", ""),
                                 settings.get("directory", ""), settings.get("uid", 990),
                                 settings.get("gid", 990), settings.get("keep_days", 30))
    if errors:
        raise BackupError("The backup settings are not usable: " +
                          "; ".join("%s %s" % (k, v) for k, v in errors.items()))
    return t


def save_folder_settings(form):
    """The form while the backup folder is mounted: only the folder inside it and the days to keep.
    The saved NFS export is kept as it is, for when the backup folder goes away."""
    t, errors = nfs.check_target("nas", "/export", str(form.get("directory") or "").strip(), 990, 990, form.get("keep_days", 30))
    errors = {k: v for k, v in errors.items() if k in ("directory", "keep_days")}
    if errors:
        return None, errors
    settings = saved_settings()
    settings.pop("folder", None)
    settings.update(directory=t.directory, keep_days=t.keep_days)
    _write(settings)
    return settings, {}


def _write(settings):
    os.makedirs(ETC, exist_ok=True)
    tmp = SETTINGS + ".new"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(settings, f)
    os.replace(tmp, SETTINGS)


def save_settings(form):
    """Checks and saves the admin page's form; returns (settings, {field: problem})."""
    t, errors = nfs.check_target(str(form.get("server") or "").strip(), str(form.get("export") or "").strip(),
                                 str(form.get("directory") or "").strip(), form.get("uid", 990),
                                 form.get("gid", 990), form.get("keep_days", 30))
    if errors:
        return None, errors
    settings = {"server": t.server, "export": t.export, "directory": t.directory, "uid": t.uid, "gid": t.gid,
                "keep_days": t.keep_days}
    _write(settings)
    return settings, {}


def clear_settings():
    try:
        os.remove(SETTINGS)
    except FileNotFoundError:
        pass


# --- status.json -----------------------------------------------------------------------

def read_status():
    try:
        with open(STATUS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(state, message, **fields):
    """state: running, ok or error. Written atomically: the admin page may be reading it."""
    data = read_status()
    data.update(fields, state=state, message=message, at=now_iso())
    if state == "ok":
        data["last_ok_at"] = data["at"]
    os.makedirs(STATUS_DIR, exist_ok=True)
    tmp = STATUS_FILE + ".new"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o640)
    os.replace(tmp, STATUS_FILE)
    log(message)


# --- making and restoring the archive --------------------------------------------------

def _excluded(rel):
    return any(rel == e or rel.startswith(e + "/") for e in EXCLUDE)


def make_archive(path):
    """printserver-config.tar.gz of INCLUDE, less EXCLUDE; returns how many files went in."""
    count = 0
    with tarfile.open(path, "w:gz") as t:
        for pattern in INCLUDE:
            for top in sorted(glob.glob(os.path.join(ROOT, pattern))):
                rel = os.path.relpath(top, ROOT)
                if _excluded(rel):
                    continue
                t.add(top, arcname=rel, recursive=False)
                count += os.path.isfile(top)
                if os.path.isdir(top) and not os.path.islink(top):
                    for d, dirs, files in os.walk(top):
                        dirs.sort()
                        for name in sorted(dirs) + sorted(files):
                            full = os.path.join(d, name)
                            r = os.path.relpath(full, ROOT)
                            if _excluded(r):
                                if name in dirs:
                                    dirs.remove(name)
                                continue
                            t.add(full, arcname=r, recursive=False)
                            count += os.path.isfile(full) and not os.path.islink(full)
    return count


def restore_archive(path):
    """Puts a backup's files back. Only paths under RESTORE_OK are written, through
    tarfile's data filter (no devices, no links out, no absolute paths)."""
    with tarfile.open(path) as t:
        members = []
        for m in t.getmembers():
            name = m.name.lstrip("./")
            if not (name + "/").startswith(RESTORE_OK) and not name.startswith(RESTORE_OK):
                raise BackupError("%s is not a print server backup (it holds %s)" % (os.path.basename(path), m.name))
            if _excluded(name):
                continue
            members.append(m)
        if not members:
            raise BackupError("%s holds nothing to restore" % os.path.basename(path))
        t.extractall(ROOT, members=members, filter="data")
    return len(members)


# --- what the commands do ---------------------------------------------------------------

def backup_now(reason="", settings=None):
    """One backup to the backup folder or the NFS export; returns the message. Raises BackupError."""
    settings = settings or load_settings()
    if not settings:
        raise BackupError(NOT_SET)
    root = settings.get("folder")
    t = None if root else target(settings)
    work = tempfile.mkdtemp(prefix="printserver-backup-")
    try:
        archive = os.path.join(work, ARCHIVE)
        files = make_archive(archive)
        folder = nfs.backup_folder_name(PREFIX)
        if root:
            message = bf.save_backup(Path(root), settings.get("directory") or "", folder, [(archive, ARCHIVE)],
                                     keep_days(settings), prefixes=[PREFIX], uid=os.getuid(), app="The print server")
        else:
            message = nfs.save_backup(t, folder, [(archive, ARCHIVE)], prefixes=[PREFIX], app="The print server")
    except (nfs.NfsError, bf.FolderError) as e:
        raise BackupError(str(e))
    except OSError as e:
        raise BackupError("the backup could not be made: %s" % e)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return "%s (%d files%s)" % (message.rstrip("."), files, ", " + reason if reason else "") + "."


def older_than(path, seconds):
    try:
        return time.time() - os.path.getmtime(path) > seconds
    except OSError:
        return True


def run():
    """One start of printserver-backup.service: do what was asked, or what is due."""
    run_now = os.path.join(CONFIG_DIR, "run-now")
    manual = os.path.exists(run_now)
    if manual:
        os.remove(run_now)  # first: a failing backup must not be started over and over by the .path unit
    settings = load_settings()
    if not settings:
        if manual:
            write_status("error", NOT_SET)
        return
    os.makedirs(STATUS_DIR, exist_ok=True)
    stamp = os.path.join(STATUS_DIR, ".last-nightly")
    if not manual and not older_than(stamp, DAY):
        return
    if not manual:
        with open(stamp, "a"):
            pass
        os.utime(stamp)
    write_status("running", "Backing up the printer setup…")
    try:
        write_status("ok", backup_now(settings=settings))
    except BackupError as e:
        write_status("error", "The backup failed: %s" % e)
        raise


def restore(path):
    n = restore_archive(path)
    for unit in ("cups", "airsaned", "ipp-usb-standalone"):
        subprocess.run(["systemctl", "try-restart", unit], timeout=120)
    return "Restored %d entries from %s; CUPS and the scanners were restarted." % (n, os.path.basename(path))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd not in ("run", "now", "restore") or (cmd == "restore") != (len(argv) == 3):
        sys.exit(__doc__)
    os.makedirs(STATE, exist_ok=True)
    lock = open(os.path.join(STATE, "backup.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("printserver-backup: another backup is running")
    try:
        if cmd == "restore":
            print(restore(argv[2]))
        elif cmd == "now":
            write_status("running", "Backing up the printer setup…")
            try:
                write_status("ok", backup_now())
            except BackupError as e:
                write_status("error", "The backup failed: %s" % e)
                raise
        else:
            run()
    except (BackupError, OSError, tarfile.TarError) as e:
        sys.exit("printserver-backup: %s" % e)


if __name__ == "__main__":
    main(sys.argv)
