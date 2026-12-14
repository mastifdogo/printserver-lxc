#!/usr/bin/env python3
"""Installs the newest release of the print server from GitHub.

  printserver-update           what printserver-update.service runs: acts on a request from the
                               admin page (update-config/run-now), on an automatic update that is
                               due (update-config/auto holds "on"), or else looks once a day
                               whether a newer release exists, installing nothing
  printserver-update install   install the newest release now, by hand
  printserver-update check     only look whether a newer release exists

printserver-update.path starts the service as soon as run-now appears (the
admin page's "Check now", or a new container's first boot), and
printserver-update.timer every night. Automatic updates are off until they are
switched on on the admin page's Updates page, and run at most once a day.

An update: finds the latest release through github.com's own redirect (no
API call, so GitHub's hourly API limit doesn't apply), or through GitHub's API
with the read-only token saved on the Updates page (a private repository
needs one: see take_token), downloads it and its
SHA256SUMS into a root-only cache and checks the checksum, backs up the
printer setup (/etc/cups, /etc/printserver), keeps a copy of the installed
programs, runs the release's own deploy/install.sh (the same script that
built the template), restarts the admin page and puts the copy back if the
page doesn't answer with the new version. What happened is written to
update-status/status.json, which the admin page shows. Debian's own packages
(CUPS, Tailscale) are not touched: apt upgrade does those.

The repository comes from /etc/printserver/update-repo (owner/name),
written by the installer.
"""
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

ETC = os.environ.get("PRINTSERVER_ETC", "/etc/printserver")
STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
SHARE = os.environ.get("PRINTSERVER_SHARE", "/usr/local/share/printserver")
CACHE = os.environ.get("PRINTSERVER_UPDATE_CACHE", "/var/cache/printserver-update")
ROOT = os.environ.get("PRINTSERVER_ROOT", "/")  # where the programs are; tests point it elsewhere
DOWNLOADS = os.environ.get("PRINTSERVER_GITHUB_DOWNLOADS", "https://github.com")
API = os.environ.get("PRINTSERVER_GITHUB_API", "https://api.github.com")
# Root 0600: a read-only GitHub token (Contents: read on this repository only),
# needed once the repository is private. The admin page hands one over in
# update-config/github-token; take_token moves it to ETC/github-token.
TOKEN_NAME = "github-token"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{20,255}$")
# The admin page's health URL: on 127.0.0.1:8080 behind Caddy; or, on a server from
# before Caddy, its own https, or plain http without a certificate.
HEALTH_URLS = os.environ.get("PRINTSERVER_HEALTH_URL",
                             "http://127.0.0.1:8080/health https://127.0.0.1/health http://127.0.0.1/health").split()
DEFAULT_REPO = "mastifdogo/printserver-lxc"
MAX_BYTES = 50 * 1024 * 1024
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
DAY = 20 * 3600  # "once a day", with room for the timer's random delay

CONFIG_DIR = os.path.join(STATE, "update-config")  # what the admin page asks for: run-now, auto
STATUS_DIR = os.path.join(STATE, "update-status")  # status.json, for the admin page
STATUS_FILE = os.path.join(STATUS_DIR, "status.json")

# What an update replaces, relative to ROOT: copied aside before installing and
# put back if the new version fails. Printers and settings are not in it
# (install.sh doesn't change them); they go in the backup instead.
PROGRAMS = [
    "usr/local/lib/printserver", "usr/local/share/printserver",
    "usr/local/sbin/printserver-admin", "usr/local/sbin/printserver-update", "usr/local/sbin/printserver-backup",
    "usr/local/sbin/printserver-firstboot", "usr/local/bin/printserver-status",
    "usr/local/bin/airsaned",
    "etc/systemd/system/printserver-*.service", "etc/systemd/system/printserver-*.timer",
    "etc/systemd/system/printserver-*.path", "etc/systemd/system/ipp-usb-standalone.service",
    "etc/systemd/system/cups.service.d/firstboot.conf",
    "etc/systemd/system/tailscaled.service.d/needs-tun.conf",
    "usr/lib/*/sane/libsane-avision.so.1.*[0-9]",  # the Raven Compact driver (not the .debian original)
]
BACKUP = ["etc/cups", "etc/printserver"]


class UpdateError(Exception):
    pass


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print("printserver-update: %s" % msg, flush=True)


def read_text(path, limit=4096):
    try:
        with open(path) as f:
            return f.read(limit).strip()
    except OSError:
        return ""


def repository():
    repo = read_text(os.path.join(ETC, "update-repo")).splitlines()
    repo = repo[0].strip() if repo else DEFAULT_REPO
    if not REPO_RE.match(repo):
        raise UpdateError("%s does not hold a repository (owner/name)" % os.path.join(ETC, "update-repo"))
    return repo


def parse_version(tag):
    """'v1.2.3' -> (1, 2, 3); None for anything else (pre-releases included)."""
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", (tag or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(latest, installed):
    new, old = parse_version(latest), parse_version(installed)
    if new is None:
        return False
    return old is None or new > old


def installed_version():
    return read_text(os.path.join(SHARE, "version")) or "unknown"


# --- status.json -------------------------------------------------------------------

_started = now()


_note = ""  # what take_token said, put before every message of this run


def write_status(state, message, **fields):
    """state: running, ok (up to date, or installed), available (a newer one exists,
    nothing installed) or error. Written atomically: the admin page may be reading it."""
    data = dict(fields, state=state, message=_note + message, installed=installed_version(),
                started_at=_started, checked_at=None if state == "running" else now(),
                token="saved" if token() else "none")
    os.makedirs(STATUS_DIR, exist_ok=True)
    tmp = STATUS_FILE + ".new"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o640)
    os.replace(tmp, STATUS_FILE)
    log(message)


# --- the GitHub token -------------------------------------------------------------

def token_file():
    return os.path.join(ETC, TOKEN_NAME)


def take_token():
    """Moves a token the admin page saved (update-config/github-token, or the word
    "clear") into the root-only token_file(), and deletes the request. Only a regular
    file is read, never through a link, and only a string that looks like a token is
    kept. Returns what to tell the page, or None when there was no request."""
    req = os.path.join(CONFIG_DIR, "github-token")
    try:
        st = os.lstat(req)
    except OSError:
        return None
    text = ""
    if not os.path.islink(req) and os.path.isfile(req) and st.st_size <= 300:
        try:
            fd = os.open(req, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as f:
                text = f.read(300).strip()
        except OSError:
            text = ""
    os.remove(req)
    if text == "clear":
        try:
            os.remove(token_file())
        except FileNotFoundError:
            pass
        return "GitHub token removed. "
    if not TOKEN_RE.match(text):
        return "That GitHub token was not saved: it doesn't look like one. "
    os.makedirs(ETC, exist_ok=True)
    tmp = token_file() + ".new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, token_file())
    return "GitHub token saved. "


def token():
    t = read_text(token_file(), 300).split("\n")[0].strip()
    return t if TOKEN_RE.match(t) else ""


def _auth(req):
    """The token, for GitHub's API only: an unredirected header, so it is not sent on
    when the API redirects a download to another host."""
    t = token()
    if t:
        req.add_unredirected_header("Authorization", "Bearer " + t)
    return req


# --- talking to GitHub -------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the redirect itself is the answer


def explain_http(code):
    if code == 401:
        return "GitHub refused the saved token (it may have expired or been deleted): save a new one on the Updates page."
    if code == 404 and token():
        return "GitHub has no published release for this server, or the saved token can't read it (it needs Contents: read)."
    if code in (403, 429):
        return "GitHub is refusing requests from this address for now (%d). Try again in an hour." % code
    if code == 404:
        return ("GitHub has no published release for this server, or the repository is private:"
                " save a read-only GitHub token on the Updates page.")
    return "GitHub answered %d." % code


_assets = {}  # name -> API id of the latest release's assets, when found through the API ("" -> the repository)


def latest_release_api(repo):
    """The newest release's tag, through the API with the token (a private repository)."""
    req = _auth(urllib.request.Request("%s/repos/%s/releases/latest" % (API, repo), headers={
        "User-Agent": "printserver-update", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"}))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        raise UpdateError(explain_http(e.code))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError("GitHub could not be reached: %s" % getattr(e, "reason", e))
    tag = body.get("tag_name") if isinstance(body, dict) else ""
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        raise UpdateError("GitHub has no published release for this server.")
    _assets.clear()
    _assets[""] = repo
    for a in body.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("id"), int):
            _assets[a["name"]] = a["id"]
    return tag


def latest_release(repo):
    """The newest release's tag. github.com answers /releases/latest with a redirect to
    /releases/tag/<tag>, skipping drafts and pre-releases. With a token, the API."""
    if token():
        return latest_release_api(repo)
    req = urllib.request.Request("%s/%s/releases/latest" % (DOWNLOADS, repo), method="HEAD",
                                 headers={"User-Agent": "printserver-update"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=30):
            location = ""  # 200: the releases page itself, so there is no release yet
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise UpdateError(explain_http(e.code))
        location = e.headers.get("Location") or ""
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError("GitHub could not be reached: %s" % getattr(e, "reason", e))
    tag = location.rsplit("/tag/", 1)[1] if "/tag/" in location else ""
    if not TAG_RE.match(tag):
        raise UpdateError("GitHub has no published release for this server (or the repository is private).")
    return tag


def fetch(url, path, limit=MAX_BYTES):
    name = url.rsplit("/", 1)[-1]
    if token() and name and name in _assets:
        # Through the API: it answers with a redirect to a signed address elsewhere.
        url = "%s/repos/%s/releases/assets/%d" % (API, _assets[""], _assets[name])
        req = _auth(urllib.request.Request(url, headers={"User-Agent": "printserver-update", "Accept": "application/octet-stream"}))
    else:
        req = urllib.request.Request(url, headers={"User-Agent": "printserver-update"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as out:
            total = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise UpdateError("the download from %s is larger than expected" % url)
                out.write(chunk)
    except urllib.error.HTTPError as e:
        raise UpdateError("%s: %s" % (url.rsplit("/", 1)[-1], explain_http(e.code)))
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError("GitHub could not be reached: %s" % getattr(e, "reason", e))


def checksum_for(sums_text, name):
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name and re.match(r"^[0-9a-f]{64}$", parts[0]):
            return parts[0]
    return None


def download_release(repo, tag, workdir):
    """Downloads and checks the release tarball; returns the unpacked directory."""
    name = "printserver-%s.tar.gz" % tag
    base = "%s/%s/releases/download/%s/" % (DOWNLOADS, repo, tag)
    fetch(base + "SHA256SUMS", os.path.join(workdir, "SHA256SUMS"), limit=65536)
    expected = checksum_for(read_text(os.path.join(workdir, "SHA256SUMS"), 65536), name)
    if not expected:
        raise UpdateError("release %s has no %s to install from" % (tag, name))
    tarball = os.path.join(workdir, name)
    fetch(base + name, tarball)
    h = hashlib.sha256()
    with open(tarball, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    if h.hexdigest() != expected:
        raise UpdateError("the download of %s does not match its checksum; nothing was installed" % name)
    target = os.path.join(workdir, "release")
    with tarfile.open(tarball) as t:
        t.extractall(target, filter="data")
    tops = os.listdir(target)
    root = os.path.join(target, tops[0]) if len(tops) == 1 else target
    if not os.path.isfile(os.path.join(root, "deploy", "install.sh")):
        raise UpdateError("release %s has no deploy/install.sh" % tag)
    return root


# --- backup, copy, roll back -------------------------------------------------------

def existing(patterns):
    out = []
    for p in patterns:
        for hit in sorted(glob.glob(os.path.join(ROOT, p))):
            if os.path.lexists(hit):
                out.append(os.path.relpath(hit, ROOT))
    return out


def tar_paths(archive, paths):
    with tarfile.open(archive, "w:gz") as t:
        for p in paths:
            t.add(os.path.join(ROOT, p), arcname=p)


def backup(tag):
    """The printer setup, before anything is installed: one backup, replaced each time."""
    for old in glob.glob(os.path.join(CACHE, "backup-before-*.tar.gz")):
        os.remove(old)
    path = os.path.join(CACHE, "backup-before-%s.tar.gz" % tag)
    tar_paths(path, existing(BACKUP))
    return path


def backup_to_nfs(installed, latest):
    """A copy on the NFS export too, when one is set on the admin page (printserver_backup).
    A failure there doesn't stop the update: the local backup above was made."""
    try:
        import printserver_backup
    except ImportError:
        return ""
    if not printserver_backup.load_settings():
        return ""
    try:
        message = printserver_backup.backup_now("before updating %s to %s" % (installed, latest))
        printserver_backup.write_status("ok", message)
        return " and on the NFS export"
    except Exception as e:  # noqa: BLE001 - whatever went wrong, the update goes on
        log("the backup to the NFS export failed: %s" % e)
        try:
            printserver_backup.write_status("error", "The backup before the update failed: %s" % e)
        except OSError:
            pass
        return " (the copy on the NFS export failed: see Settings → Backups)"


def keep_copy():
    path = os.path.join(CACHE, "previous.tar.gz")
    tar_paths(path, existing(PROGRAMS))
    return path


def put_back(copy):
    lib = os.path.join(ROOT, "usr/local/lib/printserver")
    shutil.rmtree(lib, ignore_errors=True)  # files the new version added must not stay behind
    with tarfile.open(copy) as t:
        t.extractall(ROOT, filter="fully_trusted")  # our own copy of our own files, owners kept
    systemctl("daemon-reload")
    systemctl("restart", "printserver-admin.service")


def systemctl(*args):
    try:
        return subprocess.run(["systemctl"] + list(args), timeout=120).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def healthy(version, tries=30, pause=2):
    """The admin page answers its health URL with the version just installed."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # this container's own certificate, on 127.0.0.1
    for _ in range(tries):
        time.sleep(pause)
        for url in HEALTH_URLS:
            try:
                with urllib.request.urlopen(url, timeout=3, context=ctx) as r:
                    if json.loads(r.read(4096) or b"{}").get("version") == version:
                        return True
            except (OSError, ValueError, urllib.error.URLError):
                pass
    return False


# --- what the commands do ----------------------------------------------------------

def check(repo):
    installed = installed_version()
    write_status("running", "Asking GitHub for the newest release…")
    latest = latest_release(repo)
    newer = is_newer(latest, installed)
    if newer:
        write_status("available", "Version %s is available." % latest, latest=latest)
    else:
        write_status("ok", "Up to date: %s is the newest release." % installed, latest=latest)
    return installed, latest, newer


def install(repo):
    installed, latest, newer = check(repo)
    if not newer:
        return False
    os.makedirs(CACHE, exist_ok=True)
    os.chmod(CACHE, 0o700)
    workdir = os.path.join(CACHE, latest)
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir, mode=0o700)
    try:
        write_status("running", "Downloading %s…" % latest, latest=latest)
        root = download_release(repo, latest, workdir)
        write_status("running", "Backing up the printer setup before installing %s…" % latest, latest=latest)
        try:
            saved = backup(latest)
            copy = keep_copy()
        except OSError as e:
            raise UpdateError("the backup failed, so nothing was installed: %s" % e)
        offsite = backup_to_nfs(installed, latest)
        write_status("running", "Installing %s…" % latest, latest=latest)
        p = subprocess.run(["sh", os.path.join(root, "deploy", "install.sh")], cwd=root)
        if p.returncode != 0:
            put_back(copy)
            raise UpdateError("the installer of %s failed; %s was put back (journalctl -u printserver-update)"
                              % (latest, installed))
        systemctl("daemon-reload")
        systemctl("restart", "printserver-admin.service")
        if not healthy(latest):
            put_back(copy)
            raise UpdateError("%s did not start correctly; %s was put back" % (latest, installed))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    write_status("ok", "Installed %s (was %s). The printer setup from before is in %s%s." % (latest, installed, saved, offsite),
                 latest=latest, previous=installed)
    return True


def older_than(path, seconds):
    try:
        return time.time() - os.path.getmtime(path) > seconds
    except OSError:
        return True


def touch(path):
    with open(path, "a"):
        pass
    os.utime(path)


def run(repo):
    """One start of printserver-update.service: do what was asked, or what is due."""
    global _note
    run_now = os.path.join(CONFIG_DIR, "run-now")
    manual = os.path.exists(run_now)
    if manual:
        os.remove(run_now)  # first: a failing update must not be started over and over by the .path unit
    note = take_token()
    if note is not None:
        _note, manual = note, True  # saving a token counts as "Check now", which tries it
    auto = read_text(os.path.join(CONFIG_DIR, "auto"), 8) == "on"  # only the exact word counts
    os.makedirs(STATUS_DIR, exist_ok=True)
    stamp = os.path.join(STATUS_DIR, ".last-automatic")
    due = auto and older_than(stamp, DAY)
    if manual or due:
        if due:
            touch(stamp)
        install(repo)
    elif older_than(STATUS_FILE, DAY):
        check(repo)  # automatic updates are off: only say on the admin page that one exists


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd not in ("run", "check", "install"):
        sys.exit(__doc__)
    os.makedirs(STATE, exist_ok=True)
    lock = open(os.path.join(STATE, "update.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("printserver-update: another update is running")
    try:
        repo = repository()
        if cmd == "check":
            installed, latest, newer = check(repo)
            print("installed %s, latest %s%s" % (installed, latest, ": update available" if newer else ""))
        elif cmd == "install":
            install(repo)
        else:
            run(repo)
    except UpdateError as e:
        msg = str(e)
        write_status("error", "Update failed: " + msg)
        sys.exit("printserver-update: %s" % msg)


if __name__ == "__main__":
    main(sys.argv)
