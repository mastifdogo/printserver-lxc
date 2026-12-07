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
        for bad in ("short", "has:colon-in-it", "line\nbreak-here"):
            with self.assertRaises(ValueError):
                admin.set_password(bad)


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

    def test_rate_limit_message(self):
        msg = update.explain_http(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000"}, False)
        self.assertIn("limit", msg)
        self.assertIn("GITHUB_TOKEN", msg)
        self.assertIn("private", update.explain_http(404, {}, False))


def release_tarball(tag, marker):
    """A release whose installer writes its version where the updater reads it."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        script = ('#!/bin/sh\nset -eu\nd=$(cd "$(dirname "$0")/.." && pwd)\ncp "$d/VERSION" "%s"\n' % marker).encode()
        for name, data in (("printserver-%s/deploy/install.sh" % tag, script), ("printserver-%s/VERSION" % tag, (tag + "\n").encode())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class PretendGitHub(http.server.BaseHTTPRequestHandler):
    files = {}
    seen_auth = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        PretendGitHub.seen_auth.append((self.path, self.headers.get("Authorization")))
        body = self.files.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.end_headers()
        self.wfile.write(body or b"")


class Updater(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PretendGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % self.server.server_address[1]
        update.API, update.DOWNLOADS = base + "/api", base + "/dl"
        update.STATE, update.SHARE = os.path.join(d, "state"), os.path.join(d, "share")
        update.STATUS_FILE = os.path.join(update.STATE, "update-status.json")
        os.makedirs(update.STATE)
        os.makedirs(update.SHARE)
        self.version_file = os.path.join(update.SHARE, "version")
        with open(self.version_file, "w") as f:
            f.write("v0.0.0\n")
        PretendGitHub.files, PretendGitHub.seen_auth = {}, []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def publish(self, tag, tarball=None, sums=None):
        tarball = tarball if tarball is not None else release_tarball(tag, self.version_file)
        name = "printserver-%s.tar.gz" % tag
        if sums is None:
            sums = "%s  %s\n" % (hashlib.sha256(tarball).hexdigest(), name)
        PretendGitHub.files = {
            "/api/repos/o/r/releases/latest": json.dumps({"tag_name": tag}).encode(),
            "/dl/o/r/releases/download/%s/%s" % (tag, name): tarball,
            "/dl/o/r/releases/download/%s/SHA256SUMS" % tag: sums.encode(),
        }

    def status(self):
        with open(update.STATUS_FILE) as f:
            return json.load(f)

    def test_check_installs_nothing(self):
        self.publish("v0.1.0")
        self.assertEqual(update.check("o/r", None), ("v0.0.0", "v0.1.0", True))
        self.assertEqual(self.status()["state"], "available")
        self.assertEqual(update.installed_version(), "v0.0.0")
        self.assertEqual(len(PretendGitHub.seen_auth), 1)  # asked the API only, downloaded nothing

    def test_install(self):
        self.publish("v0.1.0")
        update.install("o/r", "secret-token")
        self.assertEqual(update.installed_version(), "v0.1.0")
        self.assertEqual(self.status()["state"], "current")
        self.assertEqual(os.listdir(update.STATE), ["update-status.json"])  # the download was cleaned up
        # The token went to the API, never to the download host.
        for path, auth in PretendGitHub.seen_auth:
            self.assertEqual(auth, "Bearer secret-token" if path.startswith("/api/") else None)

    def test_up_to_date(self):
        self.publish("v0.0.0")
        update.install("o/r", None)
        self.assertEqual(self.status()["state"], "current")
        self.assertEqual(len(PretendGitHub.seen_auth), 1)

    def test_bad_checksum_installs_nothing(self):
        self.publish("v0.1.0", sums="%s  printserver-v0.1.0.tar.gz\n" % ("0" * 64))
        with self.assertRaises(update.UpdateError):
            update.install("o/r", None)
        self.assertEqual(update.installed_version(), "v0.0.0")

    def test_release_without_tarball(self):
        self.publish("v0.1.0", sums="%s  something-else\n" % ("0" * 64))
        with self.assertRaisesRegex(update.UpdateError, "no printserver-v0.1.0.tar.gz"):
            update.install("o/r", None)

    def test_no_release(self):
        with self.assertRaisesRegex(update.UpdateError, "no published release"):
            update.check("o/r", None)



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
