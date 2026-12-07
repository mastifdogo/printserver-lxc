#!/usr/bin/env python3
"""Looks for a newer release of the print server on GitHub and, only when
asked to, installs it.

  printserver-update check     see whether a newer release exists (a daily timer does this)
  printserver-update install   check, and install the newer release if there is one

Nothing is installed unless "install" is run: by the admin page's button or
by hand. A release is installed by the deploy/install.sh inside it, the same
script that built the template. Debian's own packages are not touched.

Settings, in /etc/printserver/printserver.env (all optional):
  GITHUB_TOKEN=...   a GitHub token, only if GitHub says the hourly limit is used up
  REPO=owner/name    look for releases somewhere else
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

ETC = os.environ.get("PRINTSERVER_ETC", "/etc/printserver")
STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
SHARE = os.environ.get("PRINTSERVER_SHARE", "/usr/local/share/printserver")
API = os.environ.get("PRINTSERVER_GITHUB_API", "https://api.github.com")
DOWNLOADS = os.environ.get("PRINTSERVER_GITHUB_DOWNLOADS", "https://github.com")
DEFAULT_REPO = "mastifdogo/printserver-lxc"
MAX_BYTES = 50 * 1024 * 1024
STATUS_FILE = os.path.join(STATE, "update-status.json")


class UpdateError(Exception):
    pass


def settings():
    out = {}
    try:
        with open(os.path.join(ETC, "printserver.env")) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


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
    try:
        with open(os.path.join(SHARE, "version")) as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def fetch(url, token=None, limit=MAX_BYTES):
    headers = {"User-Agent": "printserver-update", "Accept": "application/vnd.github+json"}
    if token and url.startswith(API + "/"):
        headers["Authorization"] = "Bearer " + token  # the token goes to GitHub's API only
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        raise UpdateError(explain_http(e.code, e.headers, bool(token)))
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError("GitHub could not be reached: %s" % getattr(e, "reason", e))
    if len(data) > limit:
        raise UpdateError("the download from %s is larger than expected" % url)
    return data


def explain_http(code, headers, has_token):
    if code in (403, 429) and (headers.get("x-ratelimit-remaining") == "0" or headers.get("retry-after")):
        when = ""
        try:
            reset = datetime.datetime.fromtimestamp(int(headers.get("x-ratelimit-reset")))
            when = " Try again after %s." % reset.strftime("%H:%M")
        except (TypeError, ValueError):
            pass
        hint = "" if has_token else " (GitHub allows 60 requests an hour per address without a token; " \
                                    "GITHUB_TOKEN in /etc/printserver/printserver.env raises that.)"
        return "GitHub's request limit is used up.%s%s" % (when, hint)
    if code == 404:
        return "GitHub has no published release for this server (or the repository is private)."
    if code == 401:
        return "GitHub refused the token in /etc/printserver/printserver.env."
    return "GitHub answered %d." % code


def latest_release(repo, token):
    try:
        data = json.loads(fetch("%s/repos/%s/releases/latest" % (API, repo), token, limit=2 * 1024 * 1024))
    except ValueError:
        raise UpdateError("GitHub's answer could not be read.")
    tag = data.get("tag_name") or ""
    if parse_version(tag) is None:
        raise UpdateError("the latest release has an unexpected tag: %r" % tag)
    return tag


def write_status(**fields):
    fields["checked_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(STATE, exist_ok=True)
    tmp = STATUS_FILE + ".new"
    with open(tmp, "w") as f:
        json.dump(fields, f)
    os.replace(tmp, STATUS_FILE)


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
    sums = fetch(base + "SHA256SUMS", limit=65536).decode("utf-8", "replace")
    expected = checksum_for(sums, name)
    if not expected:
        raise UpdateError("release %s has no %s to install from" % (tag, name))
    data = fetch(base + name)
    if hashlib.sha256(data).hexdigest() != expected:
        raise UpdateError("the download of %s does not match its checksum; nothing was installed" % name)
    tarball = os.path.join(workdir, name)
    with open(tarball, "wb") as f:
        f.write(data)
    target = os.path.join(workdir, "release")
    with tarfile.open(tarball) as t:
        t.extractall(target, filter="data")
    tops = os.listdir(target)
    root = os.path.join(target, tops[0]) if len(tops) == 1 else target
    if not os.path.isfile(os.path.join(root, "deploy", "install.sh")):
        raise UpdateError("release %s has no deploy/install.sh" % tag)
    return root


def check(repo, token):
    installed = installed_version()
    latest = latest_release(repo, token)
    newer = is_newer(latest, installed)
    write_status(state="available" if newer else "current", installed=installed, latest=latest,
                 message="Version %s is available." % latest if newer else "This is the latest version.")
    return installed, latest, newer


def install(repo, token):
    installed, latest, newer = check(repo, token)
    if not newer:
        print("already up to date (%s)" % installed)
        return
    print("installing %s (this server has %s)" % (latest, installed), flush=True)
    workdir = tempfile.mkdtemp(prefix="update-", dir=STATE)
    try:
        root = download_release(repo, latest, workdir)
        p = subprocess.run(["sh", os.path.join(root, "deploy", "install.sh")])
        if p.returncode != 0:
            raise UpdateError("the installer of %s failed (journalctl -u printserver-update)" % latest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    write_status(state="current", installed=latest, latest=latest, message="Updated from %s to %s." % (installed, latest))
    print("updated to %s" % latest)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd not in ("check", "install"):
        sys.exit(__doc__)
    conf = settings()
    repo = conf.get("REPO") or DEFAULT_REPO
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
        sys.exit("printserver-update: REPO in printserver.env must look like owner/name")
    token = conf.get("GITHUB_TOKEN") or None
    os.makedirs(STATE, exist_ok=True)
    lock = open(os.path.join(STATE, "update.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("printserver-update: another update is running")
    try:
        if cmd == "check":
            installed, latest, newer = check(repo, token)
            print("installed %s, latest %s%s" % (installed, latest, ": update available" if newer else ""))
        else:
            install(repo, token)
    except UpdateError as e:
        msg = str(e)
        write_status(state="error", installed=installed_version(), message=msg[0].upper() + msg[1:])
        sys.exit("printserver-update: %s" % msg)


if __name__ == "__main__":
    main(sys.argv)
