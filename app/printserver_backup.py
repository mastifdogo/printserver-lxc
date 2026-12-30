#!/usr/bin/env python3
"""Backs up the printer setup to the NAS, as Ledger does: to the backup
folder the Proxmox host passes in at /backup (docs/backup-folder.md), or
else to an NFS export set on the admin page (Settings → Backups).

  printserver-backup                what printserver-backup.service runs: a backup when
                                    the admin page asks (backup-config/run-now) or when
                                    the nightly one is due, if there is somewhere to put it
  printserver-backup now [REASON]   back up now, by hand (exit status 3: nowhere to back up to)
  printserver-backup restore FILE   put a downloaded backup (printserver-config.tar.gz)
                                    back, then restart CUPS and the scanners
  printserver-backup collect        what printserver-backup-collect.service runs: gathers
                                    root's part of the setup for the next backup

No part of a backup runs as root; all of it is the user printserver (uid 990).
"collect" puts /etc/cups and /etc/printserver, which are root's, into
COLLECTED. For that it has one capability, reading any file
(CAP_DAC_READ_SEARCH); it takes no input and its unit has no access to /backup
or the network. The backup itself hasn't got that capability: it adds what is
its own (API tokens, the Raven Compact's calibration) and writes to /backup or
the export. "now" run as root starts both, one after the other, as that user.

Each backup is a folder, printserver-<date>_<time><zone>, holding
printserver-config.tar.gz: /etc/cups (printers, their PPDs, cupsd.conf),
/etc/printserver, the API tokens and the Raven Compact's calibration, under
the names they had when all of it was root's, so any version's backup can be
restored. Not in it: the admin page's password hash and CUPS's own TLS key,
which belong to one container; a restored container keeps its own password.
The backup folder is written as ordinary files (backup_folder.py); the export
over NFSv4.2 by nfs_client.py (nothing is mounted). While the backup folder
is mounted it is used and the export is not. Backups older than the days to
keep are removed.

"restore" is for root, from the Proxmox host. The file is not trusted: only
the files in RESTORE are read from it, each written afresh as a regular file,
and one with a link, a device or a path outside the setup is refused whole.
"""
import datetime
import fcntl
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

from pathlib import Path

import backup_folder as bf
import cups_policy
import nfs_client as nfs
import service_user

STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
ROOT = os.environ.get("PRINTSERVER_ROOT", "/")  # what is backed up and restored; tests point it elsewhere
ADMIN_DIR = os.path.join(STATE, "admin")  # the admin page's own files (printserver_admin.py)
SETTINGS = os.path.join(ADMIN_DIR, "backup.json")
TOKENS = os.path.join(ADMIN_DIR, "api-tokens.json")
TOOLS_OFF = os.path.join(ADMIN_DIR, "mcp-tools-off.json")  # which tools the MCP server does not get
CALIBRATION = os.path.join(STATE, "calibration")  # the Raven Compact's; /etc/sane.d links to it
COLLECTED = os.path.join(os.environ.get("PRINTSERVER_RUN", "/run/printserver-backup"), "collected.tar")
CONFIG_DIR = os.path.join(STATE, "backup-config")  # what the admin page asks for: run-now
STATUS_DIR = os.path.join(STATE, "backup-status")  # status.json, for the admin page
STATUS_FILE = os.path.join(STATUS_DIR, "status.json")
PREFIX = "printserver"
ARCHIVE = "printserver-config.tar.gz"
DAY = 20 * 3600  # "once a night", with room for the timer's random delay

# What is collected, relative to ROOT, and what it leaves out. (The files the admin page
# had in etc/printserver until it stopped running as root may still be there after an
# upgrade, for going back to the version before: they are not the ones in use.)
COLLECT = ["etc/cups", "etc/printserver"]
EXCLUDE = ["etc/printserver/admin.hash", "etc/printserver/must-change-password", "etc/printserver/backup.json",
           "etc/printserver/api-tokens.json", "etc/printserver/github-token", "etc/printserver/github-token.new",
           "etc/printserver/github-token.tmp",  # pve-template.sh token, cut short
           "etc/cups/ssl"]
MAX_AGE = 600  # a collection older than this is from another time: the collecting failed

# What a restore writes: name in the archive -> (mode, group) for root's files, None for the
# files that belong to the admin page's user.
RESTORE = [
    (re.compile(r"etc/cups/(printers|classes)\.conf"), (0o600, "lp")),
    (re.compile(r"etc/cups/(cupsd\.conf|lpoptions)"), (0o644, "root")),
    (re.compile(r"etc/cups/ppd/[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\.ppd"), (0o640, "lp")),
    (re.compile(r"etc/printserver/outside-auth\.conf"), (0o640, service_user.USER)),
    (re.compile(r"etc/printserver/(api-tokens|mcp-tools-off)\.json"), None),
    (re.compile(r"etc/sane\.d/raven-compact-(flatfield|fringe)\.txt"), None),
]
# Where a backup's other files may be: skipped, and named in the message. Anywhere else, it is no backup of ours.
KNOWN_PLACES = ("etc/cups/", "etc/printserver/", "etc/sane.d/raven-compact-")
MAX_RESTORE = 64 * 1024 * 1024  # unpacked


class BackupError(Exception):
    pass


NOT_SET = ("There is nowhere to back up to: pass a backup folder on the NAS in from the Proxmox host "
           "(sh pve-template.sh backup <ctid> <folder>), or set an NFS export (admin page → Settings → Backups).")


def log(msg):
    print("printserver-backup: %s" % msg, flush=True)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- settings ------------------------------------------------------------------------

FOLDER_DEFAULTS = {"keep_days": 30}


def load_settings():
    """The settings as a dict, or None when there is nowhere to back up to.

    While the backup folder is mounted: its path as "folder" (found, never
    saved), with the saved days to keep; backups go straight into it, so
    "directory" is empty. Otherwise the saved NFS export, if one is set."""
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
        out.update(folder=str(root), directory="")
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
    """The form while the backup folder is mounted: only the days to keep.
    The saved NFS export is kept as it is, for when the backup folder goes away."""
    t, errors = nfs.check_target("nas", "/export", "", 990, 990, form.get("keep_days", 30))
    errors = {k: v for k, v in errors.items() if k == "keep_days"}
    if errors:
        return None, errors
    settings = saved_settings()
    settings.pop("folder", None)
    settings.update(keep_days=t.keep_days)
    _write(settings)
    return settings, {}


def _write(settings):
    os.makedirs(ADMIN_DIR, mode=0o700, exist_ok=True)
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


def current_status():
    """read_status for the page: a backup that was killed (a reboot, the unit's 15 minutes)
    never wrote how it ended, and must not look as if it were still running."""
    status = read_status()
    if status.get("state") == "running" and older_than(STATUS_FILE, 20 * 60):
        status.update(state="error", message="The last backup was cut short before it finished.")
    return status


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


def collect():
    """Root's part of the setup into COLLECTED, for this user only. Regular files and
    folders only. Replaced in one step; the last one is gone if this fails."""
    tmp = COLLECTED + ".new"
    for old in (COLLECTED, tmp):
        if os.path.lexists(old):
            os.remove(old)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f, \
            tarfile.open(fileobj=f, mode="w") as t:
        for top in COLLECT:
            for folder, dirs, files in os.walk(os.path.join(ROOT, top)):
                rel = os.path.relpath(folder, ROOT)
                dirs[:] = sorted(x for x in dirs if not _excluded(rel + "/" + x)
                                 and not os.path.islink(os.path.join(folder, x)))
                t.add(folder, arcname=rel, recursive=False)
                for name in sorted(files):
                    full = os.path.join(folder, name)
                    if not _excluded(rel + "/" + name) and os.path.isfile(full) and not os.path.islink(full):
                        t.add(full, arcname=rel + "/" + name, recursive=False)
    os.replace(tmp, COLLECTED)


def make_run_dir():
    """COLLECTED's folder, as the collecting unit's RuntimeDirectory= makes it: the backup
    user's own. Up to v0.8.5 it was root's, and stays so until the next restart."""
    d = os.path.dirname(COLLECTED)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, service_user.UID, service_user.GID)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def own_files():
    """What the backup's user adds itself: [(path, name in the archive)]."""
    out = [(TOKENS, "etc/printserver/api-tokens.json"), (TOOLS_OFF, "etc/printserver/mcp-tools-off.json")]
    out += [(os.path.join(CALIBRATION, n), "etc/sane.d/" + n)
            for n in ("raven-compact-flatfield.txt", "raven-compact-fringe.txt")]
    return [(p, n) for p, n in out if os.path.isfile(p)]


def make_archive(path):
    """printserver-config.tar.gz of what was collected and this user's own files;
    returns how many files went in."""
    try:
        fresh = time.time() - os.path.getmtime(COLLECTED) < MAX_AGE
    except OSError:
        fresh = False
    if not fresh:
        raise BackupError("root's part of the setup was not collected (journalctl -u printserver-backup-collect)")
    count = 0
    with tarfile.open(COLLECTED, "r:") as src, tarfile.open(path, "w:gz") as t:
        for m in src:
            t.addfile(m, src.extractfile(m) if m.isreg() else None)
            count += m.isreg()
        for full, name in own_files():
            t.add(full, arcname=name, recursive=False)
            count += 1
    return count


class _Limited(io.RawIOBase):
    """Stops a small file that unpacks to an enormous one."""

    def __init__(self, f):
        self.f, self.left = f, MAX_RESTORE

    def readable(self):
        return True

    def read(self, n=-1):
        data = self.f.read(min(n, self.left + 1) if n >= 0 else self.left + 1)
        self.left -= len(data)
        if self.left < 0:
            raise BackupError("the backup is larger than any print server's setup")
        return data


def read_archive(path):
    """What a restore takes from the file: ({name: bytes}, [names skipped]). Nothing is written."""
    base = os.path.basename(path)
    files, skipped = {}, []
    with gzip.open(path) as z, tarfile.open(fileobj=_Limited(z), mode="r|") as t:
        for m in t:
            name = m.name
            if name.startswith("/") or any(p in ("", ".", "..") for p in name.split("/")) or not name.isprintable():
                raise BackupError("%s is not a print server backup (it holds the path %r)" % (base, name))
            if m.isdir() and (name in ("etc", "etc/sane.d") or (name + "/").startswith(KNOWN_PLACES)):
                continue
            if not name.startswith(KNOWN_PLACES):
                raise BackupError("%s is not a print server backup (it holds %s)" % (base, name))
            if not m.isreg() or m.issparse():
                raise BackupError("%s holds something that is not a plain file (%s); nothing was restored" % (base, name))
            if not any(p.fullmatch(name) for p, _ in RESTORE):
                skipped.append(name)
                continue
            if name in files:
                raise BackupError("%s holds %s twice; nothing was restored" % (base, name))
            files[name] = t.extractfile(m).read()
    if not files:
        raise BackupError("%s holds nothing to restore" % base)
    check_files(files)
    return files, skipped


def check_files(files):
    """The restored files' contents, as far as they matter to what runs as root."""
    conf = files.get("etc/cups/cupsd.conf")
    if conf is not None:
        text = conf.decode("utf-8", "replace")
        if re.search(r"^\s*(SetEnv|PassEnv)\b", text, re.I | re.M):
            raise BackupError("the backup's cupsd.conf sets the environment of CUPS's programs; nothing was restored")
        text, missing = cups_policy.allow(text)  # one from before the admin page had a user of its own
        if missing:
            log("the restored cupsd.conf keeps the admin page from: %s" % ", ".join(missing))
        with tempfile.NamedTemporaryFile("w", prefix="cupsd.conf.") as f:
            f.write(text)
            f.flush()
            try:
                p = subprocess.run(["cupsd", "-t", "-c", f.name], capture_output=True, text=True, timeout=30)
            except OSError:
                p = None  # no CUPS here (a test)
        if p is not None and p.returncode != 0:
            raise BackupError("CUPS rejects the backup's cupsd.conf; nothing was restored")
        files["etc/cups/cupsd.conf"] = text.encode()
    tokens = files.get("etc/printserver/api-tokens.json")
    if tokens is not None:
        try:
            data = json.loads(tokens)
            ok = isinstance(data, dict) and all(
                re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", k) and isinstance(v, dict)
                and re.fullmatch(r"[0-9a-f]{64}", str(v.get("sha256"))) for k, v in data.items())
        except ValueError:
            ok = False
        if not ok:
            raise BackupError("the backup's API tokens are not readable; nothing was restored")
    tools = files.get("etc/printserver/mcp-tools-off.json")
    if tools is not None:
        try:
            names = json.loads(tools)
            ok = isinstance(names, list) and all(isinstance(n, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", n) for n in names)
        except ValueError:
            ok = False
        if not ok:
            raise BackupError("the backup's list of MCP tools is not readable; nothing was restored")


def _put(path, data, mode, group=None):
    """A new regular file in place of whatever is at path; never written through a link."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".restore.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if group and os.geteuid() == 0:
                shutil.chown(tmp, "root", group)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        os.remove(tmp)
        raise


def _put_own(files):
    """Runs as the admin page's user: its folders are its own to write."""
    for name, data in files.items():
        if name.startswith("etc/sane.d/"):
            _put(os.path.join(CALIBRATION, os.path.basename(name)), data, 0o644)  # AirSane reads it
        elif name.endswith("/mcp-tools-off.json"):
            _put(TOOLS_OFF, data, 0o600)
        else:
            _put(TOKENS, data, 0o600)


def write_files(files):
    own = {}
    for name, data in files.items():
        how = next(h for p, h in RESTORE if p.fullmatch(name))
        if how is None:
            own[name] = data
        else:
            _put(os.path.join(ROOT, name), data, *how)
    if own:
        service_user.call(_put_own, own)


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
        if root:  # first: with the mount gone, collecting root's part fails too, and is not the reason
            try:
                os.listdir(root)
            except OSError as e:
                raise BackupError(bf.explain(e, "can't open %s" % root, os.getuid(), "The print server"))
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
    except (OSError, tarfile.TarError) as e:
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


def _systemctl(*args):
    try:
        subprocess.run(["systemctl"] + list(args), timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        log("systemctl %s: %s" % (" ".join(args), e))


def restore(path):
    """Everything is read and checked before anything is written."""
    files, skipped = read_archive(path)
    cups = ("cups.socket", "cups.path", "cups.service")
    _systemctl("stop", *cups)  # it writes printers.conf itself while it runs
    try:
        write_files(files)
    finally:
        _systemctl("start", *cups)
    for unit in ("airsaned", "ipp-usb-standalone") + (
            ("printserver-admin",) if "etc/printserver/outside-auth.conf" in files else ()):
        _systemctl("try-restart", unit)
    message = "Restored %d files from %s; CUPS and the scanners were restarted." % (len(files), os.path.basename(path))
    if skipped:
        message += "\nLeft as they are here, not taken from the backup: " + ", ".join(sorted(skipped))
    return message


def now(reason=""):
    """A backup by hand, or the updater's. As root: starts the collecting and the backup as the backup's user."""
    if os.geteuid() == 0:
        make_run_dir()
        program = service_user.PYTHON + [os.path.abspath(__file__)]
        # If collecting fails, the backup says so on the admin page.
        service_user.run(program + ["collect"], capability="dac_read_search", timeout=120)
        return service_user.run(program + ["now", reason], timeout=900).returncode
    if not load_settings():
        print(NOT_SET, file=sys.stderr)
        return 3
    write_status("running", "Backing up the printer setup…")
    try:
        write_status("ok", backup_now(reason))
    except BackupError as e:
        write_status("error", "The backup failed: %s" % e)
        raise
    return 0


def main(argv):
    cmd, args = (argv[1], argv[2:]) if len(argv) > 1 else ("run", [])
    counts = {"run": (0,), "collect": (0,), "now": (0, 1), "restore": (1,)}
    if len(args) not in counts.get(cmd, ()):
        sys.exit(__doc__)
    root = os.geteuid() == 0
    try:
        if cmd == "restore":
            if not root:
                sys.exit("printserver-backup: restore needs root")
            print(restore(args[0]))
            return
        if cmd == "now" and root:
            sys.exit(now(*args))
        if root:
            sys.exit("printserver-backup: the backup does not run as root (systemctl start printserver-backup, "
                     "or printserver-backup now)")
        if cmd == "collect":
            collect()
            return
        lock = open(os.path.join(STATUS_DIR, ".lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if cmd == "run":
                # The backup that is running answers this request too. Left there, the request
                # would start this again and again until systemd gives up on the .path unit.
                try:
                    os.remove(os.path.join(CONFIG_DIR, "run-now"))
                except OSError:
                    pass
            sys.exit("printserver-backup: another backup is running")
        if cmd == "now":
            sys.exit(now(*args))
        run()
    except (BackupError, OSError, EOFError, zlib.error, tarfile.TarError, service_user.NoUser, subprocess.TimeoutExpired) as e:
        sys.exit("printserver-backup: %s" % e)


if __name__ == "__main__":
    main(sys.argv)
