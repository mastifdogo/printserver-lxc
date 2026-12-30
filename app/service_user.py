"""The user the admin page and the backup run as (printserver, uid and gid 990),
and how a command started as root becomes it.

Everything that user can write (/var/lib/printserver/admin and its other
folders) must never be written by root: a link planted there would send root's
write somewhere else. So a root command (printserver-admin from the Proxmox
host, a restore, the installer) does that part in a child process that has
given root up for good. Standard library only.
"""
import os
import pwd
import subprocess
import sys

USER = "printserver"
UID = GID = 990
# How every program here is started: without the code Python would also load from the
# home folder of whoever runs it, or from PYTHON* variables. The service user can write
# to its home; what runs as that user with a capability must not run what is there.
PYTHON = [sys.executable, "-sE"]


class NoUser(Exception):
    pass


def _entry():
    """The user's passwd entry; it must be 990:990 and nothing else."""
    try:
        e = pwd.getpwnam(USER)
    except KeyError:
        raise NoUser("there is no user %s here: run deploy/install.sh (sh pve-template.sh update <ctid>)" % USER)
    if (e.pw_uid, e.pw_gid) != (UID, GID):
        raise NoUser("user %s is %d:%d, not %d:%d" % (USER, e.pw_uid, e.pw_gid, UID, GID))
    return e


def drop():
    """Gives up root for good. Does nothing when this isn't root."""
    if os.geteuid() != 0:
        return
    e = _entry()
    os.setgroups([])
    os.setresgid(e.pw_gid, e.pw_gid, e.pw_gid)
    os.setresuid(e.pw_uid, e.pw_uid, e.pw_uid)
    os.umask(0o077)
    os.environ["HOME"] = e.pw_dir
    os.chdir("/")


def call(fn, *args):
    """fn(*args) as the service user: directly when this isn't root, else in a child
    that dropped root first. Raises OSError with the child's reason if it failed."""
    if os.geteuid() != 0:
        return fn(*args)
    _entry()
    sys.stdout.flush()
    sys.stderr.flush()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(r)
            drop()
            fn(*args)
            code = 0
        except BaseException as e:  # noqa: BLE001 - reported to the parent, whatever it was
            os.write(w, str(e).encode()[:4000])
        finally:
            os._exit(code)
    os.close(w)
    with os.fdopen(r, "rb") as f:
        said = f.read().decode("utf-8", "replace")
    _, status = os.waitpid(pid, 0)
    if status != 0:
        raise OSError(said or "the part that runs as %s failed" % USER)


def run(args, capability="net_bind_service", **kw):
    """A program as the service user, keeping one capability of root's: by default
    the right to connect from a reserved port, which NFS servers expect (nfs_client.py)."""
    _entry()
    keep = "-all,+" + capability
    return subprocess.run(["setpriv", "--reuid=%d" % UID, "--regid=%d" % GID, "--clear-groups", "--no-new-privs",
                           "--inh-caps=" + keep, "--ambient-caps=" + keep, "--bounding-set=" + keep] + args, cwd="/", **kw)
