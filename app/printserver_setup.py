#!/usr/bin/env python3
"""The user printserver (990:990) and its files. Run by deploy/install.sh, as root.

  printserver_setup.py check            can this container have the user? Changes nothing
  printserver_setup.py migrate LIB      makes the user and its folders, and moves the files the
                                        admin page needs out of root's places. LIB is where the
                                        installed version is (or isn't yet)

Safe to run again. When the installed version still runs the page as root (it
has no service_user.py), its files are copied and the originals stay: if the
new version doesn't start, the updater puts the old one back, and that looks
for them where they were. Upgrading again after that copies them again, since
the old version may have changed them. The next update after a good one
removes the originals.
"""
import grp
import os
import pwd
import subprocess
import sys

import service_user
from service_user import GID, UID, USER

ROOT = os.environ.get("PRINTSERVER_ROOT", "/")

# Where the page's files were when it ran as root -> their name in STATE/admin.
MOVED = [("etc/printserver/admin.hash", "admin.hash"),
         ("etc/printserver/must-change-password", "must-change-password"),
         ("etc/printserver/api-tokens.json", "api-tokens.json"),
         ("etc/printserver/backup.json", "backup.json"),
         ("root/printserver-admin-password", "initial-password")]
PROFILES = ["raven-compact-flatfield.txt", "raven-compact-fringe.txt"]


class SetupError(Exception):
    pass


def at(*parts):
    return os.path.join(ROOT, *parts)


def log(msg):
    print("printserver install: %s" % msg, flush=True)


def check_ids():
    """SetupError when the name or the number is somebody else's."""
    for what, by_name, by_id, want in (("user", lambda: pwd.getpwnam(USER).pw_uid, lambda: pwd.getpwuid(UID).pw_name, UID),
                                       ("group", lambda: grp.getgrnam(USER).gr_gid, lambda: grp.getgrgid(GID).gr_name, GID)):
        try:
            if by_name() != want:
                raise SetupError("this container has a %s %s with the id %d; it must be %d" % (what, USER, by_name(), want))
        except KeyError:
            pass
        try:
            if by_id() != USER:
                raise SetupError("the %s id %d belongs to %s in this container, and the print server needs it. "
                                 "Give %s another id, then update again" % (what, want, by_id(), by_id()))
        except KeyError:
            pass


def make_user():
    try:
        grp.getgrnam(USER)
    except KeyError:
        subprocess.run(["groupadd", "--system", "--gid", str(GID), USER], check=True)
    try:
        pwd.getpwnam(USER)
    except KeyError:
        subprocess.run(["useradd", "--system", "--uid", str(UID), "--gid", str(GID), "--no-create-home",
                        "--home-dir", "/var/lib/printserver/admin", "--shell", "/usr/sbin/nologin",
                        "--comment", "Print server admin page", USER], check=True)
        log("made the user %s (%d:%d)" % (USER, UID, GID))


def adopt(path, mode):
    """A folder of the user's. One that is still root's is handed over with what is in
    it; one that is the user's already is left alone: root must not chown inside it."""
    if not os.path.isdir(path):
        os.mkdir(path, 0o700)
    if os.lstat(path).st_uid == os.geteuid():
        for folder, dirs, files in os.walk(path):
            for name in dirs + files:
                os.lchown(os.path.join(folder, name), UID, GID)
        os.chmod(path, mode)
        os.lchown(path, UID, GID)  # last: until then, a run that was cut short starts over


def _mirror(folder, contents, mode):
    """Runs as the user: each file as given, or gone when it is None."""
    for name, data in contents.items():
        path = os.path.join(folder, name)
        if data is None:
            if os.path.lexists(path):
                os.remove(path)
            continue
        tmp = path + ".new"
        if os.path.lexists(tmp):
            os.remove(tmp)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def migrate(lib):
    page_was_root = not os.path.exists(os.path.join(lib, "service_user.py"))
    state = at("var/lib/printserver")
    admin, calibration = os.path.join(state, "admin"), os.path.join(state, "calibration")
    for name, mode in (("admin", 0o700), ("calibration", 0o755), ("raven", 0o700), ("backup-config", 0o750),
                       ("backup-status", 0o750)):
        adopt(os.path.join(state, name), mode)
    # Requests for root (printserver-restart@.path): root's folder, so that root can take a request
    # away with no special rights; the page's group may create files in it.
    actions = os.path.join(state, "actions")
    os.makedirs(actions, exist_ok=True)
    os.chown(actions, os.geteuid(), GID)
    os.chmod(actions, 0o770)

    old = {new: _read(at(path)) for path, new in MOVED}
    if page_was_root:
        if old["initial-password"] is not None and old["admin.hash"] is not None:
            old["must-change-password"] = b""  # the generated password is still in use: ask for another
        if any(v is not None for v in old.values()):
            service_user.call(_mirror, admin, old, 0o600)
            log("copied the admin page's files to %s" % admin)
    elif os.path.exists(os.path.join(admin, "admin.hash")):
        for path, _ in MOVED:
            if os.path.lexists(at(path)):
                os.remove(at(path))
                log("removed /%s: the admin page has its own copy" % path)

    outside = at("etc/printserver/outside-auth.conf")
    if os.path.isfile(outside) and not os.path.islink(outside):
        os.chown(outside, -1, GID)  # still written by root only
        os.chmod(outside, 0o640)

    # SANE's avision backend reads the calibration in /etc/sane.d; the page writes it in its own folder.
    if os.path.isdir(at("etc/sane.d")):
        for name in PROFILES:
            link = at("etc/sane.d", name)
            if os.path.islink(link):
                continue
            data = _read(link)
            if data is not None or page_was_root:
                service_user.call(_mirror, calibration, {name: data}, 0o644)
            if os.path.lexists(link + ".new"):
                os.remove(link + ".new")
            os.symlink("/var/lib/printserver/calibration/" + name, link + ".new")
            os.replace(link + ".new", link)


def main(argv):
    if len(argv) != {"check": 2, "migrate": 3}.get(argv[1] if len(argv) > 1 else ""):
        sys.exit(__doc__)
    try:
        check_ids()
        if argv[1] == "migrate":
            make_user()
            migrate(argv[2])
    except (SetupError, OSError, service_user.NoUser, subprocess.CalledProcessError) as e:
        sys.exit("install.sh: %s" % e)


if __name__ == "__main__":
    main(sys.argv)
