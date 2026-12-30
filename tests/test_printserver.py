"""Tests for the parts that don't need a printer: reading the output of
CUPS's and SANE's commands, passwords, and the updater against a pretend
GitHub."""
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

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

    def test_names_beyond_ascii(self):
        self.assertEqual(admin.avahi_unescape(r"B\195\188ro\032\226\128\147\0321\.2"), "Büro – 1.2")
        self.assertEqual(admin.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xffb')"])[1], "a\ufffdb")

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
        self.saved = admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.TOKENS_FILE, admin.run, admin.TOOLS_OFF_FILE
        admin.TOKENS_FILE, admin.TOOLS_OFF_FILE = d + "/api-tokens.json", d + "/mcp-tools-off.json"
        admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE = d + "/admin.hash", d + "/must-change", d + "/pw"
        self.ran = []
        admin.run = lambda args, timeout=30, stdin=None: (self.ran.append(args), (0, "", ""))[1]
        admin.SESSIONS.drop()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), admin.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.cookie = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.TOKENS_FILE, admin.run, admin.TOOLS_OFF_FILE = self.saved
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
        self.assertEqual(self.call("/api/rescan", {})[0], 403)
        self.assertEqual(self.call("/api/password", {"current": "wrong", "new": "abcd"})[0], 400)
        self.assertEqual(self.call("/api/password", {"current": "generated-one", "new": "abc"})[0], 400)  # too short
        self.assertEqual(self.call("/api/password", {"current": "generated-one", "new": "abcd"}), (200, {"ok": True}))
        self.assertFalse(os.path.exists(admin.MUST_CHANGE))
        self.assertEqual(self.call("/api/me")[1]["must_change"], False)  # still signed in, with a new session
        self.assertEqual(self.call("/api/login", {"password": "generated-one"})[0], 401)
        self.assertEqual(self.call("/api/login", {"password": "abcd"}), (200, {"ok": True, "must_change": False}))
        self.assertNotIn(["chpasswd"], self.ran)  # CUPS's own login is not the page's to change

    def test_a_password_set_from_the_host_ends_the_sign_ins_before_it(self):
        admin.set_password("mine")
        self.call("/api/login", {"password": "mine"})
        self.assertEqual(self.call("/api/me")[0], 200)
        admin.set_password("another")  # printserver-admin set-password, from the Proxmox host
        self.assertEqual(self.call("/api/me")[0], 401)
        self.assertEqual(self.call("/api/rescan", {})[0], 401)
        self.call("/api/login", {"password": "another"})
        self.assertEqual(self.call("/api/me")[0], 200)

    def test_content_length_is_digits_only(self):
        import socket
        admin.set_password("mine")
        for length, status in (("+2", b"413"), ("1_0", b"413"), ("2", b"401")):
            with socket.create_connection(self.server.server_address) as s:
                s.sendall(b"POST /api/rescan HTTP/1.1\r\nHost: x\r\nContent-Length: " + length.encode() + b"\r\n\r\n{}        ")
                self.assertEqual(s.recv(100).split()[1], status, length)

    def test_the_page_cannot_update(self):
        admin.set_password("mine")
        self.call("/api/login", {"password": "mine"})
        for what in ("run", "auto", "token"):
            self.assertEqual(self.call("/api/update/" + what, {"on": True, "token": "ghp_" + "a" * 36})[0], 400)
        self.assertEqual(self.call("/api/state")[1]["update"], {"installed": admin.installed_version()})

    def test_reset_from_the_host_sets_both_passwords_and_asks_again(self):
        admin.set_password("mine")
        with mock.patch("os.geteuid", return_value=0), mock.patch.object(admin.service_user, "drop") as drop, \
                mock.patch("builtins.print") as said:
            admin.main(["printserver-admin", "reset-password"])
        self.assertEqual(self.ran, [["chpasswd"]])
        drop.assert_called_once()
        self.assertTrue(os.path.exists(admin.MUST_CHANGE))
        with open(admin.PW_FILE) as f:
            password = f.read().strip()
        self.assertEqual(os.stat(admin.PW_FILE).st_mode & 0o777, 0o600)
        self.assertIn(password, said.call_args[0][0])
        self.assertEqual(self.call("/api/login", {"password": password}), (200, {"ok": True, "must_change": True}))

    def test_the_page_refuses_to_run_as_root(self):
        with mock.patch("os.geteuid", return_value=0), self.assertRaisesRegex(SystemExit, "does not run as root"):
            admin.serve()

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
        self.assertEqual(os.stat(admin.TOKENS_FILE).st_mode & 0o777, 0o600)
        self.assertEqual(self.get("/api/me", old), 401)
        self.assertEqual(self.get("/api/me", "pst_" + "A" * 43), 401)
        self.assertEqual(self.get("/api/me", token), 200)
        self.assertEqual(self.get("/api/logs?unit=cups", token), 200)
        self.assertEqual(self.get("/api/state", token), 200)
        for path in ("/api/backup/download?name=x", "/api/devices", "/api/drivers", "/api/raven/preview.png"):
            self.assertEqual(self.get(path, token), 403, path)
        req = urllib.request.Request(self.base + "/api/rescan", data=b"{}", headers={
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
        self.assertEqual(f["tools_from"], "/mcp-tools")
        self.assertNotIn("tools", f)
        self.assertIn("/api/mcp-tools", admin.API_TOKEN_PATHS)
        for t in admin.MCP_TOOLS:
            self.assertNotIn("method", t)
            self.assertIn("/api" + t["path"].split("?")[0], admin.API_TOKEN_PATHS)
        self.assertIn("/api" + f["check"], admin.API_TOKEN_PATHS)

    def test_mcp_tools_are_switched_here(self):
        import urllib.request
        admin.set_password("mine")
        token = admin.create_api_token("mcp-server")
        names = [t["name"] for t in admin.MCP_TOOLS]

        def listed():
            req = urllib.request.Request(self.base + "/api/mcp-tools", headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(req) as r:
                doc = json.load(r)
            self.assertEqual(doc["format"], "mcp-tools/1")
            return [t["name"] for t in doc["tools"]]

        self.assertEqual(listed(), names)
        self.assertEqual(self.get("/api/mcp", token), 403)  # the switches are the admin's
        self.assertEqual(self.call("/api/mcp", {"tools": {"logs": False}})[0], 401)
        self.assertEqual(self.call("/api/login", {"password": "mine"})[0], 200)
        for bad in (None, [], {"nope": False}, {"logs": "off"}):
            self.assertEqual(self.call("/api/mcp", {"tools": bad})[0], 400)
        code, info = self.call("/api/mcp", {"tools": {"logs": False, "backups": False}})
        self.assertEqual((code, info["connected"], [t["name"] for t in info["tools"] if not t["enabled"]]),
                         (200, True, ["logs", "backups"]))
        self.call("/api/mcp", {"tools": {"backups": True}})
        self.assertEqual(listed(), [n for n in names if n != "logs"])
        with open(admin.TOOLS_OFF_FILE, "w") as f:
            f.write("{broken")
        self.assertEqual(listed(), [])

    def raw(self, *requests):
        """Sends bytes on one connection and returns everything that comes back."""
        import socket
        with socket.create_connection(self.server.server_address[:2], timeout=5) as s:
            s.sendall(b"".join(requests))
            s.shutdown(socket.SHUT_WR)
            return b"".join(iter(lambda: s.recv(65536), b""))

    def test_a_body_nobody_reads_is_not_the_next_request(self):
        """Caddy shares its connections: a request hidden in a body would run as someone else's."""
        hidden = b"GET /health HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: 10.9.9.9\r\n\r\n"
        size = b"Content-Length: %d\r\n" % len(hidden)
        for name, head in (
                ("a GET", b"GET /health HTTP/1.1\r\nHost: x\r\n" + size),
                ("another site's POST", b"POST /api/login HTTP/1.1\r\nHost: x\r\nOrigin: http://y\r\n" + size),
                ("a token's POST", b"POST /api/rescan HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer pst_x\r\n" + size),
                ("chunks", b"POST /api/login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"),
                ("a length that is none", b"GET /health HTTP/1.1\r\nHost: x\r\nContent-Length: x\r\n")):
            answer = self.raw(head + b"\r\n", hidden)
            self.assertEqual(answer.count(b"HTTP/1.1 "), 1, name)
            self.assertIn(b"Connection: close", answer, name)
        # Requests that are read, or have no body, still share a connection.
        login = b'POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n{}'
        answer = self.raw(hidden, login, hidden)
        self.assertEqual(answer.count(b"HTTP/1.1 "), 3)

    def test_guesses_are_limited_for_one_address_only(self):
        admin.set_password("mine")
        with mock.patch.object(admin, "SESSIONS", admin.Sessions()), mock.patch.object(admin.time, "sleep"):
            codes = []
            guess = lambda: codes.append(self.call("/api/login", {"password": "no"})[0])  # noqa: E731
            threads = [threading.Thread(target=guess) for _ in range(30)]  # all at once
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual((codes.count(401), codes.count(429)), (10, 20))
            self.assertEqual(self.call("/api/login", {"password": "mine"})[0], 429)
            with mock.patch.object(admin.outside_auth, "client_ip", return_value="192.168.1.7"):
                self.assertEqual(self.call("/api/login", {"password": "mine"})[0], 200)

    def test_the_limits(self):
        s = admin.Sessions()
        for _ in range(20):  # right passwords don't count
            s.attempt_ok(s.attempt("192.168.1.7"))
        for n in range(10):  # one device's many IPv6 addresses count as one
            self.assertIsNotNone(s.attempt("fd00::%d" % (n + 1)))
        self.assertIsNone(s.attempt("fd00::ffff"))
        for n in range(40):
            self.assertIsNotNone(s.attempt("10.0.0.%d" % n))
        self.assertIsNone(s.attempt("10.0.1.1"))  # all together
        with mock.patch.object(admin.time, "time", return_value=admin.time.time() + 301):
            self.assertIsNotNone(s.attempt("fd00::1"))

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
        self.saved = {k: getattr(update, k) for k in ("DOWNLOADS", "API", "STATE", "SHARE", "ETC", "CACHE", "ROOT",
                                                      "HEALTH_URLS", "healthy", "backup_to_nas", "log")}
        update.DOWNLOADS = "http://127.0.0.1:%d" % self.server.server_address[1]
        update.API = update.DOWNLOADS + "/api"
        update.ROOT = d
        update.ETC, update.STATE = d + "/etc/printserver", d + "/var/lib/printserver"
        update.SHARE, update.CACHE = d + "/usr/local/share/printserver", d + "/var/cache/printserver-update"
        update.backup_to_nas = lambda installed, latest: ""  # test_backup.py
        self.said = []
        update.log = self.said.append
        for p in (update.ETC, update.STATE, update.SHARE, d + "/usr/local/lib/printserver", d + "/etc/cups", d + "/bin"):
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

    def program(self):
        with open(self.root + "/usr/local/lib/printserver/program") as f:
            return f.read().strip()

    def test_check_installs_nothing(self):
        self.publish("v0.1.0")
        self.assertEqual(update.check("o/r"), ("v0.0.0", "v0.1.0", True))
        self.assertEqual(update.installed_version(), "v0.0.0")
        self.assertEqual(PretendGitHub.seen, ["/o/r/releases/latest"])  # asked, downloaded nothing

    def test_installs(self):
        self.publish("v0.1.0")
        self.assertTrue(update.install("o/r"))
        self.assertEqual((update.installed_version(), self.program()), ("v0.1.0", "v0.1.0"))
        self.assertIn("installed v0.1.0 (was v0.0.0)", self.said[-1])
        self.assertEqual(sorted(os.listdir(update.CACHE)), ["backup-before-v0.1.0.tar.gz", "previous.tar.gz"])
        with tarfile.open(update.CACHE + "/backup-before-v0.1.0.tar.gz") as t:
            self.assertIn("etc/cups/printers.conf", t.getnames())
        with open(self.root + "/systemctl.log") as f:
            self.assertIn("restart printserver-admin.service", f.read())
        # again: up to date, nothing downloaded
        PretendGitHub.seen = []
        self.assertFalse(update.install("o/r"))
        self.assertIn("up to date", self.said[-1])
        self.assertEqual(PretendGitHub.seen, ["/o/r/releases/latest"])

    def test_only_root_and_only_by_hand(self):
        for argv in (["u"], ["u", "run"], ["u", "auto"]):  # what the timer and the page's request used to start
            with self.assertRaises(SystemExit):
                update.main(argv)
        with mock.patch("os.geteuid", return_value=990), self.assertRaisesRegex(SystemExit, "Proxmox host"):
            update.main(["u", "install"])

    def test_rolls_back_when_the_page_does_not_answer(self):
        self.publish("v0.1.0")
        self.stop_health()
        with self.assertRaisesRegex(update.UpdateError, "did not start correctly; v0.0.0 was put back"):
            update.install("o/r")
        self.assertEqual((update.installed_version(), self.program()), ("v0.0.0", "v0.0.0"))
        self.assertFalse(os.path.exists(self.root + "/usr/local/lib/printserver/added-by-v0.1.0"))

    def test_puts_back_a_program_that_is_running(self):
        path = self.root + "/usr/local/bin/airsaned"
        os.makedirs(os.path.dirname(path))
        shutil.copy2(shutil.which("sleep"), path)
        copy = update.CACHE + "/previous.tar.gz"
        os.makedirs(update.CACHE)
        update.tar_paths(copy, update.existing(update.PROGRAMS))
        p = subprocess.Popen([path, "60"])
        try:
            update.put_back(copy)
        finally:
            p.kill()
            p.wait()
        self.assertEqual(self.program(), "v0.0.0")

    def test_rolls_back_a_failed_installer(self):
        self.publish("v0.1.0", broken=True)
        with self.assertRaisesRegex(update.UpdateError, "installer of v0.1.0 failed"):
            update.install("o/r")
        self.assertEqual(self.program(), "v0.0.0")

    def test_bad_checksum_installs_nothing(self):
        self.publish("v0.1.0", sums="%s  printserver-v0.1.0.tar.gz\n" % ("0" * 64))
        with self.assertRaisesRegex(update.UpdateError, "checksum"):
            update.install("o/r")
        self.assertEqual(update.installed_version(), "v0.0.0")
        self.assertFalse(os.path.exists(update.CACHE + "/previous.tar.gz"))  # stopped before anything was touched

    def test_release_without_tarball(self):
        self.publish("v0.1.0", sums="%s  something-else\n" % ("0" * 64))
        with self.assertRaisesRegex(update.UpdateError, "no printserver-v0.1.0.tar.gz"):
            update.install("o/r")

    def test_no_release(self):
        with self.assertRaisesRegex(update.UpdateError, "no published release"):
            update.check("o/r")

    def test_a_private_repository_needs_the_token(self):
        self.publish("v0.1.0")
        PretendGitHub.private = True
        with self.assertRaisesRegex(update.UpdateError, "private: on the Proxmox host, sh pve-template.sh token"):
            update.install("o/r")
        token_file = update.ETC + "/github-token"
        with open(token_file, "w") as f:
            f.write("ghp_" + "b" * 36 + "\n")
        with self.assertRaisesRegex(update.UpdateError, "refused the saved token"):
            update.install("o/r")
        with open(token_file, "w") as f:
            f.write(GOOD_TOKEN + "\n")
        update.install("o/r")
        self.assertEqual(update.installed_version(), "v0.1.0")
        self.assertNotIn(GOOD_TOKEN, " ".join(self.said))
        self.assertEqual(PretendGitHub.leaks, [])  # the token went to the API only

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
        raven.STATE, raven.SHARE, raven.PROFILES = d + "/state", d + "/share", d + "/profiles"
        raven.WORK = raven.STATE + "/raven"
        raven.TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy", "raven")
        for p in (raven.STATE, raven.SHARE, raven.PROFILES, d + "/bin"):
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

    def test_numbers_no_browser_reads_are_left_out(self):
        with open(raven.fringe_file(), "w") as f:
            f.write("# dpi red blue\n150 nan 0.2\n300 0.31 -0.12\n600 inf 1\n")
        self.assertEqual(raven.fringe_entries(), [{"dpi": 300.0, "red": 0.31, "blue": -0.12}])
        json.dumps(raven.status(), allow_nan=False)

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
