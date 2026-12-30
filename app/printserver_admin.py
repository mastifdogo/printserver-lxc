#!/usr/bin/env python3
"""The print server's admin page: printers, scanners, USB devices, services
and backups, behind one password. Python's standard library only, but for
Debian's python3-jwt when it is published through the VPS (outside_auth.py).

  printserver-admin serve            run the web server (the systemd unit does)
  printserver-admin set-password     read a new admin password from stdin
                                     (--must-change: the next sign-in asks for a new one)
  printserver-admin reset-password   make a new random password and print it; the
                                     next sign-in asks for a new one
  printserver-admin mcp-connection   make the read-only API token mcp-server and print
                                     the home lab MCP server's connection file

The page runs as the user printserver (uid 990), without root. CUPS lets that
user manage printers and jobs (cups_policy.py). What needs root is a short
fixed list, ACTIONS: the page creates an empty file with a fixed name, and
systemd (printserver-restart@.path) does the one thing that name stands for.
Nothing the browser sends reaches a root command.

set-password and reset-password, run as root from the Proxmox host (pct exec),
set the password of CUPS's own pages (user admin) as well; the page can't. As
root, every command gives root up before it touches the page's files.

Every program is started with an argument list, never through a shell, and
names that come from the browser are checked against patterns first.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import nfs_client as nfs
import outside_auth
import printserver_backup as backup
import printserver_raven as raven
import service_user

STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
SHARE = os.environ.get("PRINTSERVER_SHARE", "/usr/local/share/printserver")
ADMIN_DIR = os.path.join(STATE, "admin")  # this page's own files: printserver's, 0700
HASH_FILE = os.path.join(ADMIN_DIR, "admin.hash")
MUST_CHANGE = os.path.join(ADMIN_DIR, "must-change-password")
PW_FILE = os.path.join(ADMIN_DIR, "initial-password")  # the generated one, until the admin chooses their own
TOKENS_FILE = os.path.join(ADMIN_DIR, "api-tokens.json")
TOOLS_OFF_FILE = os.path.join(ADMIN_DIR, "mcp-tools-off.json")  # Settings → MCP tools
ACTION_DIR = os.path.join(STATE, "actions")  # root's folder, where this page may only create files
MIN_PASSWORD = 4
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
CERT = "/etc/ssl/certs/ssl-cert-snakeoil.pem"
KEY = "/etc/ssl/private/ssl-cert-snakeoil.key"
ADMIN_USER = "admin"

SERVICES = ["cups", "avahi-daemon", "airsaned", "ipp-usb-standalone", "tailscaled", "ssh"]
# What the page may have restarted, and nothing else: one printserver-restart@<unit>.path each,
# enabled by the installer.
ACTIONS = ["cups", "avahi-daemon", "airsaned", "ipp-usb-standalone"]
LOGS = SERVICES + ["printserver-firstboot", "printserver-admin", "printserver-backup"]
RESCAN = ["ipp-usb-standalone", "airsaned", "cups"]
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
URI_RE = re.compile(r"^[a-z][a-z0-9+.-]*:/[!-~]+$")
MODEL_RE = re.compile(r"^[!-~]{1,400}$")
SESSION_HOURS = 12
C_ENV = dict(os.environ, LC_ALL="C", LANG="C")


def run(args, timeout=30, stdin=None):
    """Runs a program; returns (exit status, stdout, stderr). Never raises."""
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                           input=stdin, env=C_ENV)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", "%s is not installed" % args[0]
    except subprocess.TimeoutExpired:
        return 124, "", "%s did not answer in %d seconds" % (args[0], timeout)


# --- the admin password -----------------------------------------------------------

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def check_password(password, stored):
    try:
        kind, salt, _ = stored.strip().split("$")
        if kind != "scrypt":
            return False
        return hmac.compare_digest(hash_password(password, base64.b64decode(salt)), stored.strip())
    except (ValueError, TypeError):
        return False


def stored_hash():
    try:
        with open(HASH_FILE) as f:
            return f.read()
    except OSError:
        return ""


def check_new_password(password):
    if len(password) < MIN_PASSWORD:
        raise ValueError("the password needs at least %d characters" % MIN_PASSWORD)
    if "\n" in password or ":" in password:
        raise ValueError("the password can't contain a colon or a line break")


def write_private(path, text):
    """A file only this user can read, replaced in one step."""
    tmp = path + ".new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def set_password(password, keep_file=False, must_change=False):
    """The page's password. must_change: a generated one, which the next sign-in
    replaces. CUPS's own pages have a password of their own: cups_password."""
    check_new_password(password)
    write_private(HASH_FILE, hash_password(password) + "\n")
    if must_change:
        open(MUST_CHANGE, "a").close()
    else:
        try:
            os.remove(MUST_CHANGE)
        except OSError:
            pass
    if not keep_file:
        try:
            os.remove(PW_FILE)
        except OSError:
            pass


def cups_password(password):
    """The password of user admin on CUPS's own pages (port 631). Needs root, so only
    commands run from the Proxmox host come here, never the page. Returns what went wrong, or ""."""
    code, _, err = run(["chpasswd"], stdin="%s:%s\n" % (ADMIN_USER, password))
    return "" if code == 0 else err.strip() or "chpasswd failed"


# --- reading what CUPS, SANE and the system say -----------------------------------

def parse_lpstat_v(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"device for (\S+): (.+)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def parse_lpstat_p(text):
    """{name: {"state": idle|printing|paused, "detail": str}}"""
    out, current = {}, None
    for line in text.splitlines():
        m = re.match(r"printer (\S+) (.*)$", line)
        if m:
            name, rest = m.groups()
            if rest.startswith("disabled"):
                state = "paused"
            elif rest.startswith("now printing"):
                state = "printing"
            else:
                state = "idle"
            current = out[name] = {"state": state, "detail": ""}
        elif current is not None and line.startswith(("\t", " ")) and line.strip():
            current["detail"] = (current["detail"] + " " + line.strip()).strip()
    return out


def parse_lpstat_o(text):
    """Number of waiting jobs per queue (a job id is <queue>-<number>)."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"(\S+)-\d+\s", line)
        if m:
            out[m.group(1)] = out.get(m.group(1), 0) + 1
    return out


def parse_options(text):
    """lpoptions output: key=value pairs, values may be quoted."""
    out = {}
    for m in re.finditer(r"([A-Za-z0-9_.-]+)=(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|(\S*))", text):
        value = m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4)
        out[m.group(1)] = re.sub(r"\\(.)", r"\1", value)
    return out


def parse_lpinfo_devices(text):
    devices, cur = [], None
    for line in text.splitlines():
        m = re.match(r"\s*(Device: )?([a-z-]+) = (.*)$", line)
        if not m:
            continue
        if m.group(1):
            cur = {}
            devices.append(cur)
        if cur is not None:
            cur[m.group(2)] = m.group(3).strip()
    out = []
    for d in devices:
        uri = d.get("uri", "")
        if "://" not in uri or uri.startswith(("cups-brf", "cups-pdf")):
            continue  # a bare scheme ("socket", "lpd") is a kind of connection, not a device
        out.append({
            "uri": uri,
            "kind": d.get("class", ""),
            "info": d.get("info", "") or d.get("make-and-model", "") or uri,
            "model": "" if d.get("make-and-model", "") == "Unknown" else d.get("make-and-model", ""),
            "driverless": uri.startswith(("ipp://", "ipps://")) or "._ipp" in uri,
        })
    return out


def parse_lpinfo_models(text):
    out = []
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            out.append((parts[0], parts[1].strip()))
    return out


def parse_scanimage(text):
    out = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 4 and parts[0]:
            out.append({"device": parts[0], "vendor": parts[1], "model": parts[2], "kind": parts[3]})
    return out


# avahi-browse -p: "=;iface;proto;name;type;domain;host;address;port;"txt" "txt"". The name may
# hold ";", so the line is anchored on the service type that follows it.
AVAHI_RE = re.compile(r'^=;([^;]*);(IPv4|IPv6);(.*);(_uscans?\._tcp);([^;]*);([^;]*);([^;]*);(\d+);(.*)$')


def avahi_unescape(text):
    # Each backslash and three digits is one byte of UTF-8, so a letter such as é is two of them.
    text = re.sub(r"(?:\\\d{3})+", lambda m: bytes(int(d) & 255 for d in m.group(0).split("\\")[1:]).decode("utf-8", "replace"), text)
    return re.sub(r"\\(.)", r"\1", text)


def parse_avahi_uscan(text, own, tailscale_ips=()):
    """AirScan (eSCL) scanners this server announces → [{name, url, tailscale}]: the address to
    enter in Ledger's Auto sort → Scan tab (or any eSCL client). Only plain http over IPv4, on
    one of this server's own addresses (`own`); `tailscale_ips` gives the same scanner's
    address on the tailnet."""
    out, seen = [], set()
    ts4 = next((a for a in tailscale_ips if re.match(r"^\d+\.\d+\.\d+\.\d+$", a)), "")
    for line in text.splitlines():
        m = AVAHI_RE.match(line)
        if not m or m.group(2) != "IPv4" or m.group(4) != "_uscan._tcp" or m.group(7) not in own \
                or m.group(7) in tailscale_ips:
            continue
        txt = dict(t.split("=", 1) for t in re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(9)) if "=" in t)
        rs = txt.get("rs", "eSCL").strip("/") or "eSCL"
        name = avahi_unescape(txt.get("ty") or m.group(3))
        key = (m.group(8), rs)
        if key in seen:
            continue
        seen.add(key)
        url = "http://%s:%s/%s" % (m.group(7), m.group(8), rs)
        out.append({"name": name, "url": url,
                    "tailscale": "http://%s:%s/%s" % (ts4, m.group(8), rs) if ts4 else ""})
    return out


def ledger_scanners():
    code, text, _ = run(["avahi-browse", "-r", "-t", "-p", "-k", "_uscan._tcp"], timeout=15)
    if code != 0:
        return []
    ts = tailscale()
    return parse_avahi_uscan(text, set(addresses()), ts.get("addresses") or [])


def printers():
    code, text, _ = run(["lpstat", "-v"])
    uris = parse_lpstat_v(text) if code == 0 else {}
    states = parse_lpstat_p(run(["lpstat", "-p"])[1])
    jobs = parse_lpstat_o(run(["lpstat", "-o"])[1])
    m = re.search(r"destination: (\S+)", run(["lpstat", "-d"])[1])
    default = m.group(1) if m else ""
    out = []
    for name in sorted(uris):
        opts = parse_options(run(["lpoptions", "-p", name])[1])
        st = states.get(name, {"state": "idle", "detail": ""})
        out.append({
            "name": name,
            "uri": uris[name],
            "state": st["state"],
            "detail": st["detail"],
            "jobs": jobs.get(name, 0),
            "default": name == default,
            "shared": opts.get("printer-is-shared", "true") == "true",
            "description": opts.get("printer-info", ""),
            "location": opts.get("printer-location", ""),
            "model": opts.get("printer-make-and-model", ""),
        })
    return out


_models_lock = threading.Lock()
_models = None


def drivers(query):
    global _models
    with _models_lock:
        if _models is None:
            code, text, _ = run(["lpinfo", "-m"], timeout=120)
            if code != 0:
                return []
            _models = parse_lpinfo_models(text)
        models = _models
    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]
    if not words:
        return []
    hits = [(n, d) for n, d in models if all(w in d.lower() for w in words)]
    return [{"name": n, "label": d} for n, d in hits[:60]]


def usb_devices():
    code, text, _ = run(["lsusb"])
    out = []
    if not os.path.isdir("/dev/bus/usb"):
        return {"passed_in": False, "devices": out}
    for line in text.splitlines():
        m = re.match(r"Bus (\d+) Device (\d+): ID ([0-9a-f]{4}):([0-9a-f]{4})\s*(.*)$", line)
        if not m:
            continue
        bus, dev, vendor, product, label = m.groups()
        if vendor == "1d6b":
            continue  # the computer's own USB hubs
        node = "/dev/bus/usb/%s/%s" % (bus, dev)
        out.append({"id": vendor + ":" + product, "vendor": vendor, "label": label or "(no name)",
                    "usable": os.access(node, os.W_OK) and _can_open(node)})
    return {"passed_in": True, "devices": out}


def _can_open(node):
    try:
        os.close(os.open(node, os.O_RDWR))
        return True
    except OSError:
        return False


def services():
    out = []
    for unit in SERVICES:
        out.append({"unit": unit, "state": run(["systemctl", "is-active", unit])[1].strip() or "unknown",
                    "restart": unit in ACTIONS})
    return out


def tailscale():
    if not os.path.exists("/dev/net/tun"):
        return {"state": "no-device"}
    code, text, _ = run(["tailscale", "status", "--json"], timeout=10)
    if code != 0:
        return {"state": "stopped"}
    try:
        data = json.loads(text)
    except ValueError:
        return {"state": "stopped"}
    me = data.get("Self") or {}
    return {"state": data.get("BackendState", ""), "name": (me.get("DNSName") or "").rstrip("."),
            "addresses": me.get("TailscaleIPs") or []}


def addresses():
    code, text, _ = run(["hostname", "-I"])
    return text.split() if code == 0 else []


def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def installed_version():
    return read_text(os.path.join(SHARE, "version"), "unknown")


def backup_info():
    """Settings → Backups: the saved NFS export and what the last backup said.
    The backup itself runs in printserver-backup.service; this page only saves
    the settings and asks (backup-config/run-now)."""
    settings = backup.load_settings()
    status = backup.current_status()
    requested = os.path.exists(os.path.join(backup.CONFIG_DIR, "run-now"))
    label = backup.where(settings)
    return {"settings": settings, "label": label, "status": status,
            "running": requested or status.get("state") == "running"}


def backup_form(body):
    """The Backups form as nfs_client wants it, or Refused naming the fields."""
    t, errors = nfs.check_target(str(body.get("server") or "").strip(), str(body.get("export") or "").strip(),
                                 str(body.get("directory") or "").strip(), body.get("uid", 990), body.get("gid", 990),
                                 body.get("keep_days", 30))
    if errors:
        raise Refused(" ".join("%s %s." % (FIELD_NAMES.get(k, k).capitalize(), v) for k, v in errors.items()))
    return t


FIELD_NAMES = {"server": "server", "export": "export path", "directory": "folder in the export", "uid": "user id",
               "gid": "group id", "keep_days": "days to keep"}


def backup_list():
    settings = backup.load_settings() or {}
    if settings.get("folder"):
        try:
            return backup.bf.list_backups(Path(settings["folder"]), settings.get("directory") or "",
                                          prefixes=[backup.PREFIX], limit=20)
        except OSError as e:  # the host's mount stopped, the NAS is off or refuses
            raise Refused(backup.bf.explain(e, "Can't read the backup folder", os.getuid(), "The print server"))
    t = backup.target(settings)
    return [dict(b) for b in nfs.list_backups(t, prefixes=[backup.PREFIX], limit=20)]


def backup_download(name):
    """One backup's printserver-config.tar.gz, fetched from the export."""
    settings = backup.load_settings()
    if not settings:
        raise Refused("There is nowhere backups go yet.")
    work = tempfile.mkdtemp(prefix="printserver-fetch-")
    try:
        if settings.get("folder"):
            backup.bf.fetch_backup(Path(settings["folder"]), settings.get("directory") or "", name,
                                   os.path.join(work, "backup"), prefixes=[backup.PREFIX])
        else:
            nfs.fetch_backup(backup.target(settings), name, os.path.join(work, "backup"), prefixes=[backup.PREFIX])
        with open(os.path.join(work, "backup", backup.ARCHIVE), "rb") as f:
            return f.read()
    except FileNotFoundError:
        raise Refused("That folder holds no %s." % backup.ARCHIVE)
    except OSError as e:
        raise Refused(backup.bf.explain(e, "Can't read that backup", os.getuid(), "The print server"))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def state():
    return {
        "hostname": socket.gethostname(),
        "addresses": addresses(),
        "printers": printers(),
        "usb": usb_devices(),
        "services": services(),
        "tailscale": tailscale(),
        "update": {"installed": installed_version()},
        "password_file": os.path.exists(PW_FILE),
        "must_change": os.path.exists(MUST_CHANGE),
        "raven": raven.status(),
        "backup": backup_info(),
        "outside_access": outside_auth.info(Handler.outside),
        "outside_conf": outside_auth.conf_path(),
    }


# --- changing things --------------------------------------------------------------

class Refused(Exception):
    pass


def must(code_out_err, what):
    code, out, err = code_out_err
    if code != 0:
        raise Refused("%s: %s" % (what, (err or out).strip() or "exit status %d" % code))


def checked_name(name):
    if not NAME_RE.fullmatch(name or ""):
        raise Refused("A printer's name is up to 63 letters, digits, '-', '_' or '.', with no spaces.")
    return name


def add_printer(body):
    name = checked_name(body.get("name", ""))
    uri = (body.get("uri") or "").strip()
    model = (body.get("model") or "").strip()
    if not URI_RE.fullmatch(uri):
        raise Refused("That is not a printer address (it looks like usb://…, ipp://…, socket://…).")
    if not MODEL_RE.fullmatch(model):
        raise Refused("Choose a driver.")
    args = ["lpadmin", "-p", name, "-E", "-v", uri, "-m", model,
            "-o", "printer-is-shared=%s" % ("true" if body.get("shared", True) else "false")]
    for flag, key in (("-D", "description"), ("-L", "location")):
        value = " ".join(str(body.get(key) or "").split())[:120]
        if value:
            args += [flag, value]
    must(run(args, timeout=90), "CUPS could not add the printer")


def test_page_file():
    for path in ("/usr/share/cups/data/default-testpage.pdf", "/usr/share/cups/data/testprint"):
        if os.path.exists(path):
            return path
    raise Refused("This system has no test page file.")


def printer_action(name, action):
    name = checked_name(name)
    if action == "delete":
        must(run(["lpadmin", "-x", name]), "CUPS could not remove the printer")
    elif action == "default":
        must(run(["lpadmin", "-d", name]), "CUPS could not set the default")
    elif action == "pause":
        must(run(["cupsdisable", name]), "CUPS could not pause the printer")
    elif action == "resume":
        must(run(["cupsenable", name]), "CUPS could not resume the printer")
        must(run(["cupsaccept", name]), "CUPS could not resume the printer")
    elif action in ("share", "unshare"):
        must(run(["lpadmin", "-p", name, "-o", "printer-is-shared=%s" % ("true" if action == "share" else "false")]),
             "CUPS could not change sharing")
    elif action == "test":
        must(run(["lp", "-d", name, "-t", "Test page", test_page_file()]), "The test page was not accepted")
    elif action == "cancel":
        must(run(["cancel", "-a", name]), "CUPS could not cancel the jobs")
    else:
        raise Refused("Unknown action.")


def ask(action):
    """Asks for one of the fixed root actions: creates its empty request file."""
    fd = os.open(os.path.join(ACTION_DIR, action), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)


def restart(units, pickup=15, finish=90, pause=0.3):
    """Has systemd restart these services, one after the other. The unit names here
    only choose among ACTIONS; root never reads anything from the page."""
    for unit in units:
        if unit not in SERVICES:
            raise Refused("Unknown service.")
        if unit not in ACTIONS:
            raise Refused("This page can't restart %s. On the Proxmox host: pct exec <ctid> -- systemctl restart %s"
                          % (unit, unit))
    for unit in units:
        action, service = "restart-" + unit, "printserver-restart@%s.service" % unit
        request = os.path.join(ACTION_DIR, action)
        try:
            ask(action)
        except OSError as e:
            raise Refused("Restart failed: %s" % (e.strerror or e))
        end = time.time() + pickup
        while os.path.lexists(request):
            if time.time() > end:
                try:
                    os.remove(request)
                except OSError:
                    pass
                raise Refused("Restart failed: nothing took the request (is printserver-restart@%s.path running?)." % unit)
            time.sleep(pause)
        end = time.time() + finish
        while True:
            out = run(["systemctl", "show", service, "-p", "ActiveState", "-p", "Result"])[1]
            shown = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            if shown.get("ActiveState") not in ("activating", "deactivating", "reloading"):
                break
            if time.time() > end:
                raise Refused("%s has not finished restarting; look at its log." % unit)
            time.sleep(pause)
        if shown.get("Result", "success") != "success":
            raise Refused("Restart failed: look at the log of %s." % unit)


def logs(unit):
    if unit not in LOGS:
        raise Refused("Unknown service.")
    return run(["journalctl", "-u", unit, "-n", "80", "--no-pager", "-o", "short"], timeout=20)[1]


# --- read-only API tokens ----------------------------------------------------------
# For another program, such as the home lab's MCP server (`printserver-admin
# mcp-connection`). Only a SHA-256 hash of each is kept, in this page's own folder. A
# token reads the few things in API_TOKEN_PATHS and nothing else.

API_TOKEN_RE = re.compile(r"^pst_[A-Za-z0-9_-]{43}$")
API_TOKEN_PATHS = ("/api/me", "/api/state", "/api/scanners", "/api/logs", "/api/backup/list",
                   "/api/mcp-tools")


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _read_api_tokens():
    try:
        with open(TOKENS_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def create_api_token(name):
    """Makes (or replaces) the token with this name; the old one stops working."""
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", name):
        raise ValueError("a token's name is lowercase letters, digits and '-'")
    token = "pst_" + secrets.token_urlsafe(32)
    tokens = _read_api_tokens()
    tokens[name] = {"sha256": _token_hash(token), "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    write_private(TOKENS_FILE, json.dumps(tokens, indent=1))
    return token


def api_token_name(authorization):
    """None without one of our tokens; its name when it is valid; "" when it is not."""
    m = re.match(r"^Bearer\s+(\S+)$", authorization or "", re.IGNORECASE)
    if not m or not m.group(1).startswith("pst_"):
        return None
    if not API_TOKEN_RE.match(m.group(1)):
        return ""
    want = _token_hash(m.group(1))
    for name, entry in _read_api_tokens().items():
        if isinstance(entry, dict) and hmac.compare_digest(str(entry.get("sha256", "")), want):
            return name
    return ""


# --- the web server ---------------------------------------------------------------

class Sessions:
    # Wrong passwords in five minutes: from one address, so that one device can't keep
    # everyone else out, and from all of them together, for a guesser with many addresses.
    WINDOW = 300
    PER_ADDRESS = 10
    TOTAL = 50

    def __init__(self):
        self.lock = threading.Lock()
        self.tokens = {}
        self.attempts = []  # (time, address)

    def new(self, password=None):
        """password: the stored hash this sign-in was made with (stored_hash())."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self.tokens = {t: e for t, e in self.tokens.items() if e[0] > now}
            self.tokens[token] = (now + SESSION_HOURS * 3600, password)
        return token

    def valid(self, token, password=None):
        """Signed in, and with the password that is still the one: a password set from the
        Proxmox host (set-password, reset-password) ends the sign-ins made with the old one."""
        with self.lock:
            end, made_with = self.tokens.get(token, (0, None)) if token else (0, None)
            return end > time.time() and made_with == password

    def drop(self, token=None):
        with self.lock:
            if token is None:
                self.tokens.clear()
            else:
                self.tokens.pop(token, None)

    def attempt(self, address):
        """Counts a password about to be checked, or None when there were too many. It counts
        before the check, so that guesses sent all at once are limited too; attempt_ok takes
        the right one back out."""
        try:
            ip = ipaddress.ip_address(address)
            if ip.version == 6:  # one device can use any address in its /64
                address = str(ipaddress.ip_network((ip, 64), strict=False))
        except ValueError:
            pass
        with self.lock:
            now = time.time()
            self.attempts = [a for a in self.attempts if a[0] > now - self.WINDOW]
            if len(self.attempts) >= self.TOTAL or sum(a[1] == address for a in self.attempts) >= self.PER_ADDRESS:
                return None
            entry = (now, address)
            self.attempts.append(entry)
            return entry

    def attempt_ok(self, entry):
        with self.lock:
            if entry in self.attempts:
                self.attempts.remove(entry)


SESSIONS = Sessions()
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}


class Handler(BaseHTTPRequestHandler):
    server_version = "printserver-admin"
    protocol_version = "HTTP/1.1"
    timeout = 60
    secure = False
    behind_caddy = False
    outside = None   # outside_auth settings, when published through the VPS

    def log_message(self, fmt, *args):
        pass

    def send_body(self, status, body, ctype, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        for k, v in extra:
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, data, status=200, extra=()):
        self.send_body(status, json.dumps(data).encode(), "application/json", extra)

    def close_unless_read(self):
        """A request's body that is never read would be taken for the next request on the
        same connection. Caddy shares its connections between clients, so someone could
        hide a request of their own in one, with any X-Forwarded-For. So: a request with a
        body ends the connection, unless do_POST reads it."""
        if self.headers.get("Transfer-Encoding") or (self.headers.get("Content-Length") or "0").strip() != "0":
            self.close_connection = True

    def token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "ps_session":
                return v
        return ""

    def is_https(self):
        """Over HTTPS: served with the certificate here, or by Caddy, which says so in
        X-Forwarded-Proto (the page then listens on 127.0.0.1 only, so only Caddy can)."""
        return self.secure or (self.behind_caddy and (self.headers.get("X-Forwarded-Proto") or "").lower() == "https")

    def cookie(self, token, max_age):
        return ("Set-Cookie", "ps_session=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d%s"
                % (token, max_age, "; Secure" if self.is_https() else ""))

    def must_change(self):
        """Until the generated password is replaced, the page does nothing else."""
        if os.path.exists(MUST_CHANGE):
            self.send_json({"error": "Choose your own password first.", "must_change": True}, 403)
            return True
        return False

    def refuse_outside(self):
        """Outside access through the VPS (outside_auth.py): from the gateway's address,
        a valid Pocket ID sign-in before anything else, /health and the page included."""
        if self.outside is None:
            return False
        result = outside_auth.check(self.outside, self.client_address[0], self.headers)
        if result is None:
            return False
        if isinstance(result, dict):
            print("outside request %s from %s (%s)" % (urlparse(self.path).path, result["user"]["sub"],
                                                      result["user"].get("email") or "-"), flush=True)
            return False
        status, message = result
        self.send_body(status, (message + "\n").encode(), "text/plain; charset=utf-8",
                       [("WWW-Authenticate", "Bearer")] if status == 401 else ())
        return True

    def do_GET(self):
        self.close_unless_read()
        if self.refuse_outside():
            return
        url = urlparse(self.path)
        if url.path == "/health":
            # For the updater (is the new version up?) and monitoring; says nothing private.
            return self.send_json({"ok": True, "version": installed_version()})
        if not url.path.startswith("/api/"):
            return self.static(url.path)
        api_token = api_token_name(self.headers.get("Authorization"))
        if api_token == "":
            return self.send_json({"error": "This API token is not valid; make a new one with printserver-admin mcp-connection."},
                                  401, [("WWW-Authenticate", "Bearer")])
        if api_token is not None:
            if url.path not in API_TOKEN_PATHS:
                return self.send_json({"error": "API tokens can't read this."}, 403)
        elif not SESSIONS.valid(self.token(), stored_hash()):
            return self.send_json({"error": "Log in first."}, 401)
        if url.path == "/api/me":
            return self.send_json({"must_change": os.path.exists(MUST_CHANGE), "hostname": socket.gethostname()})
        if api_token is None and self.must_change():
            return
        q = parse_qs(url.query)
        try:
            if url.path == "/api/state":
                self.send_json(state())
            elif url.path == "/api/devices":
                code, text, err = run(["lpinfo", "--timeout", "8", "-l", "-v"], timeout=60)
                if code != 0:
                    raise Refused("CUPS could not list devices: " + (err.strip() or "no answer"))
                self.send_json({"devices": parse_lpinfo_devices(text)})
            elif url.path == "/api/scanners":
                code, text, _ = run(["scanimage", "-f", "%d\t%v\t%m\t%t%n"], timeout=60)
                self.send_json({"scanners": parse_scanimage(text),
                                "driverless": run(["ipp-usb", "status"], timeout=10)[1].strip(),
                                "ledger": ledger_scanners()})
            elif url.path == "/api/drivers":
                self.send_json({"drivers": drivers((q.get("q") or [""])[0])})
            elif url.path == "/api/raven/preview.png":
                try:
                    with open(os.path.join(raven.WORK, "preview.png"), "rb") as f:
                        self.send_body(200, f.read(), "image/png")
                except OSError:
                    self.send_json({"error": "No test scan yet."}, 404)
            elif url.path == "/api/mcp-tools":
                self.send_json(mcp_published())
            elif url.path == "/api/mcp":
                self.send_json(mcp_info())
            elif url.path == "/api/backup/list":
                self.send_json({"backups": backup_list()})
            elif url.path == "/api/backup/download":
                name = (q.get("name") or [""])[0]
                data = backup_download(name)
                self.send_body(200, data, "application/gzip", extra=[
                    ("Content-Disposition", 'attachment; filename="%s.tar.gz"' % name)])
            elif url.path == "/api/logs":
                self.send_json({"text": logs((q.get("unit") or [""])[0])})
            else:
                self.send_json({"error": "Not found."}, 404)
        except (Refused, backup.BackupError, backup.bf.FolderError, nfs.NfsError) as e:
            self.send_json({"error": str(e)}, 400)
        except (ConnectionError, TimeoutError):
            raise  # the browser is gone
        except OSError as e:
            self.send_json({"error": "That failed on the server: %s." % (e.strerror or e)}, 500)

    do_HEAD = do_GET

    def static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.realpath(os.path.join(STATIC, name))
        if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
            return self.send_body(404, b"Not found", "text/plain")
        with open(full, "rb") as f:
            self.send_body(200, f.read(), TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))

    def do_POST(self):
        keep = not self.close_connection
        self.close_unless_read()
        if self.refuse_outside():
            return
        url = urlparse(self.path)
        if api_token_name(self.headers.get("Authorization")) is not None:
            return self.send_json({"error": "API tokens can only read."}, 403)
        # A page on another site must not be able to post here with the admin's cookie.
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != (self.headers.get("Host") or ""):
            return self.send_json({"error": "Cross-site request refused."}, 403)
        if self.headers.get("Transfer-Encoding"):
            return self.send_json({"error": "Send the request with a Content-Length."}, 411)
        # Digits only, as Caddy reads it: int() would also take "+5" and "1_0".
        length = self.headers.get("Content-Length") or "0"
        length = int(length) if re.fullmatch(r"[0-9]{1,9}", length) else -1
        if length < 0 or length > 65536:
            return self.send_json({"error": "Request too large."}, 413)
        data = self.rfile.read(length)
        if keep and len(data) == length:
            self.close_connection = False
        try:
            body = json.loads(data or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send_json({"error": "Bad request."}, 400)

        if url.path == "/api/login":
            return self.login(body)
        if not SESSIONS.valid(self.token(), stored_hash()):
            return self.send_json({"error": "Log in first."}, 401)
        if url.path == "/api/password":
            return self.change_password(body)
        if url.path != "/api/logout" and self.must_change():
            return
        try:
            self.send_json(self.change(url.path, body) or {"ok": True})
        except (Refused, raven.RavenError, backup.BackupError, backup.bf.FolderError, nfs.NfsError) as e:
            self.send_json({"error": str(e)}, 400)
        except (ConnectionError, TimeoutError):
            raise  # the browser is gone
        except OSError as e:
            self.send_json({"error": "That failed on the server: %s." % (e.strerror or e)}, 500)

    def try_password(self, password, stored):
        """True or False; None when this address (or all together) guessed wrong too often."""
        entry = SESSIONS.attempt(outside_auth.client_ip(self.client_address[0], self.headers))
        if entry is None:
            self.send_json({"error": "Too many wrong passwords. Wait five minutes."}, 429)
            return None
        if check_password(password, stored):
            SESSIONS.attempt_ok(entry)
            return True
        return False

    def login(self, body):
        stored = stored_hash()
        if not stored:
            return self.send_json({"error": "No admin password is set. On the Proxmox host: "
                                            "pct exec <ctid> -- printserver-admin reset-password"}, 503)
        right = self.try_password(str(body.get("password") or ""), stored)
        if right is None:
            return
        if not right:
            time.sleep(1)
            return self.send_json({"error": "Wrong password."}, 401)
        self.send_json({"ok": True, "must_change": os.path.exists(MUST_CHANGE)},
                       extra=[self.cookie(SESSIONS.new(stored), SESSION_HOURS * 3600)])

    def change_password(self, body):
        """Every other session ends; this browser stays signed in."""
        right = self.try_password(str(body.get("current") or ""), stored_hash())
        if right is None:
            return
        if not right:
            return self.send_json({"error": "The current password is wrong."}, 400)
        try:
            set_password(str(body.get("new") or ""))
        except ValueError as e:
            return self.send_json({"error": str(e)[0].upper() + str(e)[1:] + "."}, 400)
        SESSIONS.drop()
        cookie = self.cookie(SESSIONS.new(stored_hash()), SESSION_HOURS * 3600)
        self.send_json({"ok": True}, extra=[cookie])

    def change(self, path, body):
        parts = path.strip("/").split("/")[1:]
        if parts == ["logout"]:
            SESSIONS.drop(self.token())
        elif parts == ["printers"]:
            add_printer(body)
        elif len(parts) == 3 and parts[0] == "printers":
            printer_action(parts[1], parts[2])
        elif len(parts) == 3 and parts[0] == "services" and parts[2] == "restart":
            restart([parts[1]])
        elif parts == ["mcp"]:
            mcp_switch(body.get("tools"))
            return mcp_info()
        elif parts == ["rescan"]:
            restart(RESCAN)
        elif parts == ["raven", "flatfield"]:
            return raven.flat_step(str(body.get("step") or ""))
        elif parts == ["raven", "flatfield", "restart"]:
            raven.restart_flat()
        elif parts == ["raven", "fringe"]:
            try:
                return raven.fringe_step(int(body.get("dpi") or 0))
            except (TypeError, ValueError):
                raise Refused("Unknown resolution.")
        elif parts == ["raven", "preview"]:
            return raven.preview()
        elif parts == ["raven", "reset"]:
            raven.reset(str(body.get("what") or ""))
        elif parts == ["backup", "settings"] and backup.bf.mounted():
            _, errors = backup.save_folder_settings(body)
            if errors:
                raise Refused(" ".join("%s %s." % (FIELD_NAMES.get(k, k).capitalize(), v) for k, v in errors.items()))
        elif parts == ["backup", "settings"]:
            t = backup_form(body)
            backup.save_settings({"server": t.server, "export": t.export, "directory": t.directory,
                                  "uid": t.uid, "gid": t.gid, "keep_days": t.keep_days})
        elif parts == ["backup", "clear"]:
            backup.clear_settings()
        elif parts == ["backup", "test"] and backup.bf.mounted():
            ok, message, _ = backup.bf.test(backup.bf.mounted(), "",
                                            uid=os.getuid(), app="The print server")
            return {"ok": ok, "message": message}
        elif parts == ["backup", "test"]:
            ok, message, _ = nfs.test_target(backup_form(body), app="The print server")
            return {"ok": ok, "message": message}
        elif parts == ["backup", "run"]:
            if not backup.load_settings():
                raise Refused("Save an NFS export first.")
            os.makedirs(backup.CONFIG_DIR, mode=0o750, exist_ok=True)
            with open(os.path.join(backup.CONFIG_DIR, "run-now"), "w"):
                pass
        else:
            raise Refused("Not found.")


class Redirect(BaseHTTPRequestHandler):
    """Port 80 only sends browsers to the HTTPS page."""
    timeout = 20
    https_port = 443

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0] if not (self.headers.get("Host") or "").startswith("[") \
            else (self.headers.get("Host") or "").split("]")[0] + "]"
        if not re.match(r"^[A-Za-z0-9.\-\[\]:]+$", host or ""):
            host = "localhost"
        port = "" if self.https_port == 443 else ":%d" % self.https_port
        self.send_response(301)
        self.send_header("Location", "https://%s%s/" % (host, port))
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_POST = do_GET


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A browser that hangs up mid-answer is not worth a traceback in the log.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, ssl.SSLError)):
            super().handle_error(request, client_address)


class Server6(Server):
    """One socket for IPv4 and IPv6."""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def listen(port, handler):
    try:
        return Server6(("::", port), handler)
    except OSError:
        return Server(("0.0.0.0", port), handler)  # a system with IPv6 turned off


def serve():
    if os.geteuid() == 0:
        sys.exit("printserver-admin: the page does not run as root (systemctl start printserver-admin)")
    # A bad settings file stops the page here rather than leaving outside access unchecked.
    try:
        Handler.outside = outside_auth.load()
    except PermissionError as e:
        sys.exit("printserver-admin: %s. On the Proxmox host: pct exec <ctid> -- sh -c "
                 "'chgrp printserver %s && chmod 0640 %s && systemctl restart printserver-admin'"
                 % (e, outside_auth.conf_path(), outside_auth.conf_path()))
    except (OSError, ValueError) as e:
        sys.exit("printserver-admin: %s" % e)
    if Handler.outside:
        print("outside access: requests from the gateway %s need a Pocket ID sign-in (group %s)"
              % (Handler.outside.gateway_ip, Handler.outside.group), flush=True)
    # HTTPS through Caddy (printserver-tls): the page listens on 127.0.0.1 only,
    # and Caddy answers on ports 80 and 443 with this container's own certificate.
    addr = os.environ.get("PRINTSERVER_ADDR", "")
    if addr:
        host, _, port = addr.rpartition(":")
        if host not in ("127.0.0.1", "localhost") or not port.isdigit():
            sys.exit("printserver-admin: PRINTSERVER_ADDR must be 127.0.0.1:<port>, not %r" % addr)
        Handler.behind_caddy = True
        print("admin page on http://127.0.0.1:%s, behind Caddy (https)" % port, flush=True)
        Server(("127.0.0.1", int(port)), Handler).serve_forever()
        return
    # Without Caddy (a container from before it, or a test): the page's own TLS.
    https_port = int(os.environ.get("PRINTSERVER_HTTPS_PORT", "443"))
    http_port = int(os.environ.get("PRINTSERVER_HTTP_PORT", "80"))
    use_tls = os.environ.get("PRINTSERVER_NO_TLS") != "1" and os.path.exists(CERT) and os.path.exists(KEY)
    if not use_tls:
        print("no TLS certificate (or PRINTSERVER_NO_TLS=1): serving plain HTTP on port %d" % http_port, flush=True)
        listen(http_port, Handler).serve_forever()
        return
    Handler.secure = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpsd = listen(https_port, Handler)
    # The handshake happens in the connection's own thread, so one stalled
    # client can't hold up everyone else.
    httpsd.socket = ctx.wrap_socket(httpsd.socket, server_side=True, do_handshake_on_connect=False)
    Redirect.https_port = https_port
    threading.Thread(target=listen(http_port, Redirect).serve_forever, daemon=True).start()
    print("admin page on https port %d (http port %d redirects)" % (https_port, http_port), flush=True)
    httpsd.serve_forever()


MCP_ABOUT = ("The print server: CUPS printers (their state, queue and where they are), scanners, the "
             "container's services and their logs, and backups. Read only: printing, adding a "
             "printer or changing anything is done on its admin page.")

MCP_TOOLS = [
    {"name": "status", "title": "Printers and services",
     "description": "Every printer with its state (idle, printing, stopped), jobs waiting, address and model; the USB "
                    "devices; each service and whether it runs; the installed version and the backup status.",
     "path": "/state"},
    {"name": "scanners", "title": "Scanners",
     "description": "The scanners SANE finds (USB and network), and the ones shared with Ledger. Takes a few seconds.",
     "path": "/scanners"},
    {"name": "logs", "title": "A service's log",
     "description": "The last 80 lines of one service's log, to see why a printer or scanner misbehaves.",
     "path": "/logs",
     "params": {"unit": {"type": "string", "required": True, "description": "The service",
                         "enum": sorted(LOGS)}}},
    {"name": "backups", "title": "Backups", "description": "The backups of the print server's settings, newest first.",
     "path": "/backup/list"},
]


# Which of them the MCP server gets is switched on the admin page (Settings → MCP tools).
# It asks /api/mcp-tools every minute and offers Claude what that lists. Only the names
# switched off are kept, so a tool that a later version adds starts switched on.
TOOLS_LOCK = threading.Lock()


def _tools_off():
    try:
        with open(TOOLS_OFF_FILE) as f:
            names = json.load(f)
        if isinstance(names, list):
            return {n for n in names if isinstance(n, str)}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        pass
    return {t["name"] for t in MCP_TOOLS}  # not readable: rather none than one that was switched off


def mcp_published():
    """What the MCP server is told: the tools that are switched on, and only those."""
    off = _tools_off()
    return {"format": "mcp-tools/1", "about": MCP_ABOUT, "tools": [t for t in MCP_TOOLS if t["name"] not in off]}


def mcp_info():
    """For the admin page: every tool with its switch, and whether the MCP server has a token."""
    off = _tools_off()
    return {"connected": "mcp-server" in _read_api_tokens(),
            "tools": [{"name": t["name"], "title": t["title"], "description": t["description"],
                       "enabled": t["name"] not in off} for t in MCP_TOOLS]}


def mcp_switch(change):
    """{name: True or False}; the tools not named stay as they are."""
    names = {t["name"] for t in MCP_TOOLS}
    if not isinstance(change, dict) or not all(n in names and isinstance(on, bool) for n, on in change.items()):
        raise Refused("Send tools: each tool's name with true or false.")
    with TOOLS_LOCK:
        off = _tools_off()
        for name, on in change.items():
            (off.discard if on else off.add)(name)
        write_private(TOOLS_OFF_FILE, json.dumps(sorted(off)))


def mcp_connection_file(base_url, token, ca):
    return {
        "format": "mcp-connection/1",
        "name": "printserver",
        "title": "Print server",
        "about": MCP_ABOUT,
        "base_url": base_url.rstrip("/") + "/api",
        "token": token,
        **({"ca": ca} if ca else {}),
        "check": "/me",
        "enabled": True,
        "tools_from": "/mcp-tools",
    }


def mcp_connection(args):
    """Prints the connection file on stdout, and nothing else. Run as root (printserver-tls
    reads a root-only file), which it gives up before writing the token:
    sh pve-template.sh connect <mcp-ctid> <ctid> printserver-admin (in mastifdogo/mcp-server)."""
    url = ""
    while args:
        a = args.pop(0)
        if a.startswith("--url="):
            url = a.split("=", 1)[1]
        elif a == "--url" and args:
            url = args.pop(0)
        else:
            print("usage: printserver-admin mcp-connection [--url https://print.lan]", file=sys.stderr)
            return 2
    ca = ""
    try:
        with open("/etc/caddy/printserver/root.crt") as f:
            ca = f.read()
    except OSError:
        pass
    if not url:
        try:
            url = subprocess.run(["printserver-tls", "url"], capture_output=True, text=True, timeout=20).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            url = ""
        if not ca or not re.match(r"^https://[^<>/\s]+/?$", url):
            ip = (run(["hostname", "-I"])[1].split() or [""])[0]
            if not ip:
                print("can't tell this container's address; pass --url https://<its name>", file=sys.stderr)
                return 1
            url = "https://%s" % ip
            if not ca:
                print("warning: no Caddy root certificate here; the MCP server must trust this address's certificate", file=sys.stderr)
    if not re.match(r"^https?://[^/?#\s]+/?$", url):
        print("--url must be like https://print.lan (no path)", file=sys.stderr)
        return 2
    service_user.drop()
    token = create_api_token("mcp-server")
    print(json.dumps(mcp_connection_file(url, token, ca), indent=2))
    print("Made the read-only API token mcp-server (any older one stopped working).", file=sys.stderr)
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd in ("set-password", "reset-password"):
        root = os.geteuid() == 0
        try:
            if cmd == "set-password":
                password = sys.stdin.readline().rstrip("\n")
                check_new_password(password)
            else:
                password = secrets.token_urlsafe(12)
            err = cups_password(password) if root else ""
            service_user.drop()
            if cmd == "reset-password":
                write_private(PW_FILE, password + "\n")
            set_password(password, keep_file=cmd == "reset-password" or "--keep-file" in argv,
                         must_change=cmd == "reset-password" or "--must-change" in argv)
        except (ValueError, OSError, service_user.NoUser) as e:
            sys.exit("printserver-admin: %s" % e)
        if cmd == "reset-password":
            print("New admin password: %s\n(also in %s; the next sign-in asks for your own)" % (password, PW_FILE))
        if err:
            sys.exit("printserver-admin: the page's password is set, but not the one of CUPS's own pages: %s" % err)
        if not root:
            print("Only the page's password changed: CUPS's own pages (user %s) need this run as root." % ADMIN_USER,
                  file=sys.stderr)
    elif cmd == "mcp-connection":
        try:
            sys.exit(mcp_connection(argv[2:]))
        except (OSError, service_user.NoUser) as e:
            sys.exit("printserver-admin: %s" % e)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
