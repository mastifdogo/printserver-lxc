"""Tests for the parts that don't need a printer: reading the output of
CUPS's and SANE's commands, passwords, and the updater against a pretend
GitHub."""
import hashlib
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import printserver_admin as admin  # noqa: E402
import printserver_update as update  # noqa: E402


class Parsing(unittest.TestCase):
    def test_lpstat(self):
        self.assertEqual(admin.parse_lpstat_v("device for Office: usb://HP/LaserJet?serial=1\ndevice for b-2: ipp://x/ipp/print\n"),
                         {"Office": "usb://HP/LaserJet?serial=1", "b-2": "ipp://x/ipp/print"})
        p = admin.parse_lpstat_p("printer Office is idle.  enabled since Sun\nprinter b-2 disabled since Sun -\n\tPaused\n"
                                 "printer c now printing c-4.  enabled since Sun\n")
        self.assertEqual(p["Office"]["state"], "idle")
        self.assertEqual(p["b-2"], {"state": "paused", "detail": "Paused"})
        self.assertEqual(p["c"]["state"], "printing")
        self.assertEqual(admin.parse_lpstat_o("b-2-12  root  1024  Sun\nb-2-13  root  1024  Sun\nOffice-1  root  1  Sun\n"),
                         {"b-2": 2, "Office": 1})

    def test_options(self):
        o = admin.parse_options("copies=1 printer-info='Front desk' printer-is-shared=false printer-make-and-model='HP \\'x\\''")
        self.assertEqual(o["printer-info"], "Front desk")
        self.assertEqual(o["printer-is-shared"], "false")
        self.assertEqual(o["printer-make-and-model"], "HP 'x'")

    def test_devices(self):
        text = ("Device: uri = socket\n        class = network\n        info = AppSocket/HP JetDirect\n"
                "Device: uri = usb://Brother/HL-L2350DW?serial=E1\n        class = direct\n        info = Brother HL-L2350DW\n"
                "        make-and-model = Brother HL-L2350DW series\n        device-id = MFG:Brother;\n        location = \n"
                "Device: uri = ipp://EPSON%20ET-2850._ipp._tcp.local/\n        class = network\n        info = EPSON ET-2850\n"
                "        make-and-model = Unknown\n")
        d = admin.parse_lpinfo_devices(text)
        self.assertEqual([x["uri"] for x in d], ["usb://Brother/HL-L2350DW?serial=E1", "ipp://EPSON%20ET-2850._ipp._tcp.local/"])
        self.assertFalse(d[0]["driverless"])
        self.assertEqual(d[0]["model"], "Brother HL-L2350DW series")
        self.assertTrue(d[1]["driverless"])
        self.assertEqual(d[1]["model"], "")

    def test_models_and_scanners(self):
        self.assertEqual(admin.parse_lpinfo_models("everywhere IPP Everywhere\ndrv:///x.drv/a.ppd Brother HL-2030, using brlaser\n")[1],
                         ("drv:///x.drv/a.ppd", "Brother HL-2030, using brlaser"))
        self.assertEqual(admin.parse_scanimage("genesys:libusb:001:004\tCanon\tLiDE 220\tflatbed scanner\n\n"),
                         [{"device": "genesys:libusb:001:004", "vendor": "Canon", "model": "LiDE 220", "kind": "flatbed scanner"}])

    def test_ledger_scanner_addresses(self):
        text = "\n".join([
            "+;eth0;IPv4;Canon\\032LiDE\\032220;_uscan._tcp;local",
            '=;eth0;IPv4;Canon\\032LiDE\\032220;_uscan._tcp;local;printserver.local;192.168.1.50;8090;"rs=eSCL" "ty=Canon LiDE 220" "uuid=1"',
            '=;eth0;IPv6;Canon\\032LiDE\\032220;_uscan._tcp;local;printserver.local;fe80::1;8090;"rs=eSCL" "ty=Canon LiDE 220"',
            '=;tailscale0;IPv4;Canon\\032LiDE\\032220;_uscan._tcp;local;printserver.local;100.101.1.2;8090;"rs=eSCL" "ty=Canon LiDE 220"',
            '=;eth0;IPv4;Epson\\032GT\\059 2;_uscan._tcp;local;printserver.local;192.168.1.50;8090;"ty=Epson GT" "rs=eSCL/1b2c-uuid" "note=x"',
            '=;eth0;IPv4;HP\\032Tank\\032\\040USB\\041;_uscan._tcp;local;printserver.local;192.168.1.50;60000;"rs=eSCL" "txtvers=1"',
            '=;eth0;IPv4;HP\\032Tank\\032\\040USB\\041;_uscans._tcp;local;printserver.local;192.168.1.50;60000;"rs=eSCL"',
            '=;eth0;IPv4;Office\\032MFP;_uscan._tcp;local;mfp.local;192.168.1.77;80;"rs=eSCL" "ty=Office MFP"',
        ])
        got = admin.parse_avahi_uscan(text, {"192.168.1.50", "100.101.1.2"}, ["100.101.1.2", "fd7a::1"])
        self.assertEqual(got, [
            {"name": "Canon LiDE 220", "url": "http://192.168.1.50:8090/eSCL", "tailscale": "http://100.101.1.2:8090/eSCL"},
            {"name": "Epson GT", "url": "http://192.168.1.50:8090/eSCL/1b2c-uuid", "tailscale": "http://100.101.1.2:8090/eSCL/1b2c-uuid"},
            {"name": "HP Tank (USB)", "url": "http://192.168.1.50:60000/eSCL", "tailscale": "http://100.101.1.2:60000/eSCL"},
        ])
        self.assertEqual(admin.parse_avahi_uscan(text, {"192.168.1.50"})[0]["tailscale"], "")
        self.assertEqual(admin.parse_avahi_uscan("", {"192.168.1.50"}), [])

    def test_names_and_addresses(self):
        for bad in ("", "-x", "a b", "a/b", "a;rm", "x" * 64):
            with self.assertRaises(admin.Refused):
                admin.checked_name(bad)
        self.assertEqual(admin.checked_name("HP_LaserJet-2.floor"), "HP_LaserJet-2.floor")
        with self.assertRaises(admin.Refused):
            admin.add_printer({"name": "ok", "uri": "not a uri", "model": "everywhere"})
        with self.assertRaises(admin.Refused):
            admin.add_printer({"name": "ok", "uri": "-E", "model": "everywhere"})


class Passwords(unittest.TestCase):
    def test_hash(self):
        stored = admin.hash_password("correct horse")
        self.assertTrue(admin.check_password("correct horse", stored))
        self.assertFalse(admin.check_password("wrong", stored))
        self.assertFalse(admin.check_password("x", ""))
        self.assertFalse(admin.check_password("x", "plain$a$b"))
        self.assertNotEqual(stored, admin.hash_password("correct horse"))

    def test_rules(self):
        for bad in ("abc", "has:colon-in-it", "line\nbreak-here"):
            with self.assertRaises(ValueError):
                admin.set_password(bad)


class FirstPassword(unittest.TestCase):
    """The generated password must be replaced at the first sign-in, and the page
    does nothing else until it is."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.saved = admin.ETC, admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.run
        admin.ETC = d
        admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE = d + "/admin.hash", d + "/must-change", d + "/pw"
        admin.run = lambda args, timeout=30, stdin=None: (0, "", "")  # no chpasswd here
        admin.SESSIONS.drop()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), admin.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.cookie = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        admin.ETC, admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.run = self.saved
        self.tmp.cleanup()

    def call(self, path, body=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req) as r:
                code, headers, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            code, headers, data = e.code, e.headers, e.read()
        c = headers.get("Set-Cookie")
        if c:
            self.cookie = c.split(";")[0]
        return code, json.loads(data or b"{}")

    def test_must_change_then_free(self):
        admin.set_password("generated-one", keep_file=True, must_change=True)
        self.assertEqual(self.call("/api/login", {"password": "generated-one"}), (200, {"ok": True, "must_change": True}))
        self.assertEqual(self.call("/api/me")[1]["must_change"], True)
        code, body = self.call("/api/state")
        self.assertEqual((code, body["must_change"]), (403, True))
        self.assertEqual(self.call("/api/update/run", {})[0], 403)
        self.assertEqual(self.call("/api/password", {"current": "wrong", "new": "abcd"})[0], 400)
        self.assertEqual(self.call("/api/password", {"current": "generated-one", "new": "abc"})[0], 400)  # too short
        self.assertEqual(self.call("/api/password", {"current": "generated-one", "new": "abcd"}), (200, {"ok": True}))
        self.assertFalse(os.path.exists(admin.MUST_CHANGE))
        self.assertEqual(self.call("/api/me")[1]["must_change"], False)  # still signed in, with a new session
        self.assertEqual(self.call("/api/login", {"password": "generated-one"})[0], 401)
        self.assertEqual(self.call("/api/login", {"password": "abcd"}), (200, {"ok": True, "must_change": False}))

    def test_a_github_token_is_handed_to_the_updater(self):
        saved_cfg = admin.UPDATE_CONFIG
        admin.UPDATE_CONFIG = self.tmp.name + "/update-config"
        try:
            admin.set_password("mine")
            self.call("/api/login", {"password": "mine"})
            token = "github_pat_" + "a" * 40
            for bad in ("", "short", "github_pat_aaaaaaaaaaaaaaaaaaaaaaaa; reboot"):
                self.assertEqual(self.call("/api/update/token", {"token": bad})[0], 400)
            self.assertFalse(os.path.exists(admin.UPDATE_CONFIG + "/github-token"))
            self.assertEqual(self.call("/api/update/token", {"token": " %s\n" % token})[0], 200)
            req = admin.UPDATE_CONFIG + "/github-token"
            with open(req) as f:
                self.assertEqual(f.read(), token + "\n")
            self.assertEqual(os.stat(req).st_mode & 0o777, 0o600)
            self.assertEqual(admin.update_status()["token"], "pending")
            self.assertEqual(self.call("/api/update/token", {"clear": True})[0], 200)
            with open(req) as f:
                self.assertEqual(f.read(), "clear\n")
        finally:
            admin.UPDATE_CONFIG = saved_cfg

    def test_reset_asks_again(self):
        admin.set_password("mine")
        self.assertFalse(os.path.exists(admin.MUST_CHANGE))
        admin.reset_password()
        self.assertTrue(os.path.exists(admin.MUST_CHANGE))

    def get(self, path, token):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_api_token_reads_only_what_it_may(self):
        import urllib.error
        import urllib.request
        admin.set_password("generated-one", keep_file=True, must_change=True)   # tokens don't wait for it
        old = admin.create_api_token("mcp-server")
        token = admin.create_api_token("mcp-server")
        self.assertEqual(os.stat(admin.ETC + "/api-tokens.json").st_mode & 0o777, 0o600)
        self.assertEqual(self.get("/api/me", old), 401)
        self.assertEqual(self.get("/api/me", "pst_" + "A" * 43), 401)
        self.assertEqual(self.get("/api/me", token), 200)
        self.assertEqual(self.get("/api/logs?unit=cups", token), 200)
        self.assertEqual(self.get("/api/state", token), 200)
        for path in ("/api/backup/download?name=x", "/api/devices", "/api/drivers", "/api/raven/preview.png"):
            self.assertEqual(self.get(path, token), 403, path)
        req = urllib.request.Request(self.base + "/api/update/run", data=b"{}", headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)
        # Without a token nothing changed: a session is still needed.
        self.assertEqual(self.call("/api/state")[0], 401)

    def test_connection_file(self):
        f = admin.mcp_connection_file("https://print.lan/", "pst_x", "")
        self.assertEqual((f["format"], f["name"], f["base_url"]), ("mcp-connection/1", "printserver", "https://print.lan/api"))
        self.assertLessEqual(len(f["about"]), 1000)
        for t in f["tools"]:
            self.assertNotIn("method", t)
            self.assertIn("/api" + t["path"].split("?")[0], admin.API_TOKEN_PATHS)
        self.assertIn("/api" + f["check"], admin.API_TOKEN_PATHS)

    def test_health_needs_no_login(self):
        code, body = self.call("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("version", body)


class Versions(unittest.TestCase):
    def test_compare(self):
        self.assertTrue(update.is_newer("v0.1.0", "v0.0.9"))
        self.assertTrue(update.is_newer("v0.10.0", "v0.9.0"))
        self.assertFalse(update.is_newer("v0.1.0", "v0.1.0"))
        self.assertFalse(update.is_newer("v0.1.0", "v0.2.0"))
        self.assertFalse(update.is_newer("v1.0.0-rc.1", "v0.1.0"))  # never a pre-release
        self.assertTrue(update.is_newer("v0.1.0", "unknown"))
        self.assertTrue(update.is_newer("v0.1.0", "v0.1.0-rc.1"))

    def test_checksums(self):
        sums = "%s  printserver-v1.0.0.tar.gz\n%s *other\n" % ("a" * 64, "b" * 64)
        self.assertEqual(update.checksum_for(sums, "printserver-v1.0.0.tar.gz"), "a" * 64)
        self.assertEqual(update.checksum_for(sums, "other"), "b" * 64)
        self.assertIsNone(update.checksum_for(sums, "missing"))

    def test_refusals_are_explained(self):
        self.assertIn("hour", update.explain_http(429))
        self.assertIn("private", update.explain_http(404))


def release_tarball(tag, root, broken=False):
    """A release whose installer installs a pretend program and its version, the way
    deploy/install.sh does (into PRINTSERVER_ROOT); a broken one fails half-way."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        script = ('#!/bin/sh\nset -eu\nd=$(cd "$(dirname "$0")/.." && pwd)\n'
                  'echo "%s" > "%s/usr/local/lib/printserver/program"\n'
                  'touch "%s/usr/local/lib/printserver/added-by-%s"\n'
                  '%s'
                  'cp "$d/VERSION" "%s/usr/local/share/printserver/version"\n'
                  % (tag, root, root, tag, "exit 3\n" if broken else "", root)).encode()
        for name, data in (("printserver-%s/deploy/install.sh" % tag, script), ("printserver-%s/VERSION" % tag, (tag + "\n").encode())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


GOOD_TOKEN = "github_pat_" + "a" * 40


class PretendGitHub(http.server.BaseHTTPRequestHandler):
    """github.com: /releases/latest redirects to the tag, assets are downloads.
    /api/...: api.github.com, which answers only GOOD_TOKEN. private: github.com
    answers 404, as for a private repository."""
    files = {}
    latest = None
    seen = []
    private = False
    leaks = []

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.answer(head=True)

    def do_GET(self):
        self.answer()

    def send(self, code, body=b"", head=False, location=None):
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def api(self, head):
        auth = self.headers.get("Authorization", "")
        if auth != "Bearer " + GOOD_TOKEN:
            return self.send(401 if auth else 404, head=head)
        names = sorted(p.rsplit("/", 1)[1] for p in self.files)
        if self.path == "/api/repos/o/r/releases/latest" and self.latest:
            body = json.dumps({"tag_name": self.latest, "assets": [{"id": i + 1, "name": n} for i, n in enumerate(names)]})
            return self.send(200, body.encode(), head)
        n = self.path.rsplit("/", 1)[-1]
        if (self.path.startswith("/api/repos/o/r/releases/assets/") and n.isdigit() and 1 <= int(n) <= len(names)
                and self.headers.get("Accept") == "application/octet-stream"):
            # on to a signed address on another host
            port = self.server.server_address[1]
            return self.send(302, head=head, location="http://localhost:%d/signed/%s/%s" % (port, self.latest, names[int(n) - 1]))
        return self.send(404, head=head)

    def answer(self, head=False):
        PretendGitHub.seen.append(self.path)
        if self.path.startswith("/api/"):
            return self.api(head)
        if self.path.startswith("/signed/"):
            if self.headers.get("Authorization"):
                PretendGitHub.leaks.append(self.path)
            self.path = "/o/r/releases/download/" + self.path[len("/signed/"):]
        elif self.private:
            return self.send(404, head=head)
        if self.path == "/o/r/releases/latest" and self.latest:
            self.send_response(302)
            self.send_header("Location", "https://github.com/o/r/releases/tag/%s" % self.latest)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.files.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        if not head:
            self.wfile.write(body or b"")


class Health(http.server.BaseHTTPRequestHandler):
    """The admin page's /health, answering with whatever version is installed."""
    version_file = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        with open(self.version_file) as f:
            body = json.dumps({"ok": True, "version": f.read().strip()}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Updater(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.root = self.tmp.name
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PretendGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.health = None
        self.saved = {k: getattr(update, k) for k in ("DOWNLOADS", "API", "_note", "STATE", "SHARE", "ETC", "CACHE", "ROOT",
                                                      "CONFIG_DIR", "STATUS_DIR", "STATUS_FILE", "HEALTH_URLS", "healthy")}
        update.DOWNLOADS = "http://127.0.0.1:%d" % self.server.server_address[1]
        update.API = update.DOWNLOADS + "/api"
        update.ROOT = d
        update.ETC, update.STATE = d + "/etc/printserver", d + "/var/lib/printserver"
        update.SHARE, update.CACHE = d + "/usr/local/share/printserver", d + "/var/cache/printserver-update"
        update.CONFIG_DIR, update.STATUS_DIR = update.STATE + "/update-config", update.STATE + "/update-status"
        update.STATUS_FILE = update.STATUS_DIR + "/status.json"
        for p in (update.ETC, update.CONFIG_DIR, update.SHARE, d + "/usr/local/lib/printserver", d + "/etc/cups", d + "/bin"):
            os.makedirs(p)
        with open(update.SHARE + "/version", "w") as f:
            f.write("v0.0.0\n")
        with open(d + "/usr/local/lib/printserver/program", "w") as f:
            f.write("v0.0.0\n")
        with open(d + "/etc/cups/printers.conf", "w") as f:
            f.write("<Printer office>\n")
        with open(update.ETC + "/update-repo", "w") as f:
            f.write("o/r\n")
        # systemctl that only says what it was asked
        with open(d + "/bin/systemctl", "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s/systemctl.log"\n' % d)
        os.chmod(d + "/bin/systemctl", 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = d + "/bin:" + self.old_path
        Health.version_file = update.SHARE + "/version"
        self.start_health()
        real_healthy = update.healthy
        update.healthy = lambda version: real_healthy(version, tries=3, pause=0.1)
        PretendGitHub.files, PretendGitHub.latest, PretendGitHub.seen = {}, None, []
        PretendGitHub.private, PretendGitHub.leaks = False, []
        update._assets.clear()

    def start_health(self):
        self.health = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
        threading.Thread(target=self.health.serve_forever, daemon=True).start()
        update.HEALTH_URLS = ["http://127.0.0.1:%d/health" % self.health.server_address[1]]

    def stop_health(self):
        self.health.shutdown()
        self.health.server_close()
        self.health = None

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(update, k, v)
        os.environ["PATH"] = self.old_path
        self.server.shutdown()
        self.server.server_close()
        if self.health:
            self.stop_health()
        self.tmp.cleanup()

    def publish(self, tag, tarball=None, sums=None, broken=False):
        tarball = tarball if tarball is not None else release_tarball(tag, self.root, broken)
        name = "printserver-%s.tar.gz" % tag
        if sums is None:
            sums = "%s  %s\n" % (hashlib.sha256(tarball).hexdigest(), name)
        PretendGitHub.latest = tag
        PretendGitHub.files = {
            "/o/r/releases/download/%s/%s" % (tag, name): tarball,
            "/o/r/releases/download/%s/SHA256SUMS" % tag: sums.encode(),
        }

    def status(self):
        with open(update.STATUS_FILE) as f:
            return json.load(f)

    def program(self):
        with open(self.root + "/usr/local/lib/printserver/program") as f:
            return f.read().strip()

    def ask(self, what="run-now", value=""):
        with open(os.path.join(update.CONFIG_DIR, what), "w") as f:
            f.write(value)

    def test_nothing_asked_only_looks_once_a_day(self):
        self.publish("v0.1.0")
        update.run("o/r")
        self.assertEqual(self.status()["state"], "available")
        self.assertEqual(update.installed_version(), "v0.0.0")
        self.assertEqual(PretendGitHub.seen, ["/o/r/releases/latest"])  # asked, downloaded nothing
        update.run("o/r")
        self.assertEqual(len(PretendGitHub.seen), 1)  # not again the same day

    def test_run_now_installs_and_is_used_up(self):
        self.publish("v0.1.0")
        self.ask()
        update.run("o/r")
        self.assertEqual((update.installed_version(), self.program()), ("v0.1.0", "v0.1.0"))
        self.assertFalse(os.path.exists(update.CONFIG_DIR + "/run-now"))
        s = self.status()
        self.assertEqual((s["state"], s["installed"], s["previous"]), ("ok", "v0.1.0", "v0.0.0"))
        self.assertEqual(sorted(os.listdir(update.CACHE)), ["backup-before-v0.1.0.tar.gz", "previous.tar.gz"])
        with tarfile.open(update.CACHE + "/backup-before-v0.1.0.tar.gz") as t:
            self.assertIn("etc/cups/printers.conf", t.getnames())
        with open(self.root + "/systemctl.log") as f:
            self.assertIn("restart printserver-admin.service", f.read())
        # a second request: up to date, nothing downloaded
        PretendGitHub.seen = []
        self.ask()
        update.run("o/r")
        self.assertEqual(self.status()["state"], "ok")
        self.assertIn("Up to date", self.status()["message"])
        self.assertEqual(PretendGitHub.seen, ["/o/r/releases/latest"])

    def test_rolls_back_when_the_page_does_not_answer(self):
        self.publish("v0.1.0")
        self.stop_health()
        self.ask()
        with self.assertRaisesRegex(update.UpdateError, "did not start correctly; v0.0.0 was put back"):
            update.run("o/r")
        self.assertEqual((update.installed_version(), self.program()), ("v0.0.0", "v0.0.0"))
        self.assertFalse(os.path.exists(self.root + "/usr/local/lib/printserver/added-by-v0.1.0"))

    def test_rolls_back_a_failed_installer(self):
        self.publish("v0.1.0", broken=True)
        self.ask()
        with self.assertRaisesRegex(update.UpdateError, "installer of v0.1.0 failed"):
            update.run("o/r")
        self.assertEqual(self.program(), "v0.0.0")

    def test_bad_checksum_installs_nothing(self):
        self.publish("v0.1.0", sums="%s  printserver-v0.1.0.tar.gz\n" % ("0" * 64))
        self.ask()
        with self.assertRaisesRegex(update.UpdateError, "checksum"):
            update.run("o/r")
        self.assertEqual(update.installed_version(), "v0.0.0")
        self.assertFalse(os.path.exists(update.CACHE + "/previous.tar.gz"))  # stopped before anything was touched

    def test_release_without_tarball(self):
        self.publish("v0.1.0", sums="%s  something-else\n" % ("0" * 64))
        with self.assertRaisesRegex(update.UpdateError, "no printserver-v0.1.0.tar.gz"):
            update.install("o/r")

    def test_no_release(self):
        with self.assertRaisesRegex(update.UpdateError, "no published release"):
            update.check("o/r")

    def test_automatic_only_when_on_and_once_a_day(self):
        self.publish("v0.1.0")
        self.ask("auto", "yes")  # only the exact word "on" counts
        update.run("o/r")
        self.assertEqual(update.installed_version(), "v0.0.0")
        os.remove(update.STATUS_FILE)
        self.ask("auto", "on")
        update.run("o/r")
        self.assertEqual(update.installed_version(), "v0.1.0")
        self.publish("v0.2.0")
        update.run("o/r")  # the same day: not again
        self.assertEqual(update.installed_version(), "v0.1.0")

    def test_a_private_repository_needs_the_token_saved_on_the_page(self):
        self.publish("v0.1.0")
        PretendGitHub.private = True
        self.ask()
        with self.assertRaisesRegex(update.UpdateError, "private: save a read-only GitHub token on the Updates page"):
            update.run("o/r")
        self.ask("github-token", GOOD_TOKEN + "\n")
        update._note = ""
        update.run("o/r")
        self.assertFalse(os.path.exists(update.CONFIG_DIR + "/github-token"))
        token_file = update.ETC + "/github-token"
        with open(token_file) as f:
            self.assertEqual(f.read().strip(), GOOD_TOKEN)
        self.assertEqual(os.stat(token_file).st_mode & 0o777, 0o600)
        s = self.status()
        self.assertEqual((s["state"], update.installed_version(), s["token"]), ("ok", "v0.1.0", "saved"))
        self.assertTrue(s["message"].startswith("GitHub token saved. Installed v0.1.0"))
        self.assertNotIn(GOOD_TOKEN, json.dumps(s))
        self.assertEqual(PretendGitHub.leaks, [])  # the token went to the API only
        self.ask("github-token", "clear")
        with self.assertRaisesRegex(update.UpdateError, "private"):  # and without it, the private repository is shut again
            update.run("o/r")
        self.assertFalse(os.path.exists(token_file))
        self.assertEqual(self.status()["token"], "none")

    def test_a_refused_or_malformed_token_or_a_link_is_reported_and_not_kept(self):
        self.publish("v0.1.0")
        PretendGitHub.private = True
        token_file = update.ETC + "/github-token"
        with open(token_file, "w") as f:
            f.write("ghp_" + "b" * 36 + "\n")
        self.ask()
        with self.assertRaisesRegex(update.UpdateError, "refused the saved token"):
            update.run("o/r")
        os.remove(token_file)
        for junk in ("not a token", "short", "github_pat_aaaaaaaaaaaaaaaaaaaaaaaa;id"):
            self.ask("github-token", junk)
            with self.assertRaises(update.UpdateError):
                update.run("o/r")
            self.assertFalse(os.path.exists(token_file))
            self.assertIn("was not saved", self.status()["message"])
        os.symlink(update.ETC + "/update-repo", update.CONFIG_DIR + "/github-token")
        self.assertEqual(update.take_token(), "That GitHub token was not saved: it doesn't look like one. ")
        self.assertFalse(os.path.lexists(update.CONFIG_DIR + "/github-token"))
        self.assertFalse(os.path.exists(token_file))

    def test_repository_comes_from_roots_file(self):
        self.assertEqual(update.repository(), "o/r")
        with open(update.ETC + "/update-repo", "w") as f:
            f.write("../../evil\n")
        with self.assertRaises(update.UpdateError):
            update.repository()


import printserver_raven as raven  # noqa: E402


class Raven(unittest.TestCase):
    """Calibration from start to finish, with a pretend scanner."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        raven.STATE, raven.SHARE, raven.SANE_D = d + "/state", d + "/share", d + "/sane.d"
        raven.WORK = raven.STATE + "/raven"
        raven.TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy", "raven")
        for p in (raven.STATE, raven.SHARE, raven.SANE_D, d + "/bin"):
            os.makedirs(p)
        with open(raven.SHARE + "/raven-backend", "w") as f:
            f.write("SANE 1.3.1, raven-driver test\n")
        os.symlink(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake-scanimage"), d + "/bin/scanimage")
        self.old_path, self.old_connected = os.environ["PATH"], raven.connected
        os.environ["PATH"] = d + "/bin:" + self.old_path
        raven.connected = lambda: True
        os.environ.pop("FAKE_PAGE", None)

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        os.environ.pop("FAKE_PAGE", None)
        raven.connected = self.old_connected
        self.tmp.cleanup()

    def test_brightness_calibration(self):
        self.assertEqual(raven.status()["flat_next"], "warmup")
        with self.assertRaisesRegex(raven.RavenError, "not the next step"):
            raven.flat_step("gray")
        for step in raven.FLAT_STEPS[:-1]:
            self.assertEqual(raven.flat_step(step), {"finished": False})
        self.assertEqual(raven.status()["flat_done"], raven.FLAT_STEPS[:-1])
        self.assertIsNone(raven.status()["flatfield"])
        result = raven.flat_step("gray")
        self.assertTrue(result["finished"])
        self.assertIn("Largest correction", result["report"])
        with open(raven.flat_file()) as f:
            rows = [line.split() for line in f if not line.startswith("#")]
        self.assertEqual(len(rows), int(8.5 * raven.FLAT_DPI))
        self.assertGreater(float(rows[0][1]), 1.3)            # the dark end is lifted
        self.assertLess(float(rows[len(rows) // 2][1]), 1.1)  # the middle is left alone
        s = raven.status()
        self.assertTrue(s["flatfield"])
        self.assertEqual(s["flat_done"], [])                  # the scans are gone
        self.assertEqual(os.listdir(raven.WORK), [])

    def test_a_page_with_text_is_not_a_blank_sheet(self):
        os.environ["FAKE_PAGE"] = "text"
        with self.assertRaisesRegex(raven.RavenError, "not blank"):
            raven.flat_step("warmup")
        self.assertEqual(raven.status()["flat_done"], [])

    def test_fringe_calibration(self):
        os.environ["FAKE_PAGE"] = "text"
        result = raven.fringe_step(150)
        self.assertIn("Saved 150 dpi", result["report"])
        self.assertEqual([e["dpi"] for e in raven.status()["fringe"]], [150.0])
        raven.reset("fringe")
        self.assertEqual(raven.status()["fringe"], [])
        with self.assertRaises(raven.RavenError):
            raven.fringe_step(1200)

    def test_blank_sheet_cannot_calibrate_fringes(self):
        with self.assertRaisesRegex(raven.RavenError, "too few edges"):
            raven.fringe_step(150)
        self.assertEqual(raven.status()["fringe"], [])

    def test_failures_are_explained(self):
        os.environ["FAKE_PAGE"] = "fail"
        with self.assertRaisesRegex(raven.RavenError, "Wi-Fi off"):
            raven.flat_step("warmup")
        raven.connected = lambda: False
        with self.assertRaisesRegex(raven.RavenError, "not connected"):
            raven.preview()
        os.remove(raven.SHARE + "/raven-backend")
        with self.assertRaisesRegex(raven.RavenError, "no Raven driver"):
            raven.preview()

    def test_preview_is_a_png(self):
        raven.preview()
        with open(raven.WORK + "/preview.png", "rb") as f:
            data = f.read()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        self.assertEqual((width, height), (850, 400))
        import zlib
        raw = zlib.decompress(data[data.index(b"IDAT") + 4:data.index(b"IEND") - 8])
        self.assertEqual(len(raw), height * (1 + width * 3))


if __name__ == "__main__":
    unittest.main()
