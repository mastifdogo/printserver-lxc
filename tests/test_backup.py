"""Backups of the printer setup to an NFS export (printserver_backup.py), the
admin page's Settings → Backups, and the updater's copy before an update,
against the fake NFS server."""
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nfs_client as nfs  # noqa: E402
import printserver_admin as admin  # noqa: E402
import printserver_backup as backup  # noqa: E402
import printserver_update as update  # noqa: E402
from fake_nfs import start_fake_nfs  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class Setup(unittest.TestCase):
    """A scratch root with a printer setup, a fake NFS server and backup's paths pointed at both."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.root = os.path.join(self.tmp.name, "root")
        write(d + "/etc/cups/printers.conf", "<Printer office>\n</Printer>\n")
        write(d + "/etc/cups/ppd/office.ppd", "*PPD-Adobe: \"4.3\"\n")
        write(d + "/etc/cups/cupsd.conf", "Listen *:631\n")
        write(d + "/etc/cups/ssl/server.key", "SECRET KEY")
        write(d + "/etc/printserver/update-repo", "o/r\n")
        write(d + "/etc/printserver/admin.hash", "pbkdf2$secret")
        write(d + "/etc/printserver/must-change-password", "")
        write(d + "/etc/sane.d/raven-compact-flatfield.txt", "calibration\n")
        write(d + "/etc/sane.d/avision.conf", "not ours\n")
        self.export = os.path.join(self.tmp.name, "nfs", "mnt", "tank", "backups")
        os.makedirs(self.export)
        self.nfs = start_fake_nfs(os.path.join(self.tmp.name, "nfs"))
        self.addCleanup(self.nfs.close)
        env = mock.patch.dict(os.environ, {"NFS_CLIENT_PORT": str(self.nfs.port), "NFS_CLIENT_RESERVED_PORT": "0"})
        env.start()
        self.addCleanup(env.stop)
        state = d + "/var/lib/printserver"
        for k, v in {"ROOT": d, "ETC": d + "/etc/printserver", "STATE": state,
                     "SETTINGS": d + "/etc/printserver/backup.json",
                     "CONFIG_DIR": state + "/backup-config", "STATUS_DIR": state + "/backup-status",
                     "STATUS_FILE": state + "/backup-status/status.json"}.items():
            p = mock.patch.object(backup, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.settings = {"server": "127.0.0.1", "export": "/mnt/tank/backups", "directory": "printserver",
                         "uid": 990, "gid": 990, "keep_days": 30}

    def backups(self):
        d = os.path.join(self.export, "printserver")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def archive_names(self, folder):
        with tarfile.open(os.path.join(self.export, "printserver", folder, backup.ARCHIVE)) as t:
            return sorted(m.name for m in t.getmembers())


class Backups(Setup):
    def test_settings_are_checked_and_saved_for_root_only(self):
        _, errors = backup.save_settings(dict(self.settings, export="no-slash", keep_days=0))
        self.assertEqual(set(errors), {"export", "keep_days"})
        self.assertIsNone(backup.load_settings())
        saved, errors = backup.save_settings(dict(self.settings, export="/mnt/tank/backups/"))
        self.assertEqual(errors, {})
        self.assertEqual(saved["export"], "/mnt/tank/backups")
        self.assertEqual(backup.load_settings(), saved)
        self.assertEqual(os.stat(backup.SETTINGS).st_mode & 0o777, 0o600)
        backup.clear_settings()
        self.assertIsNone(backup.load_settings())

    def test_what_goes_in_and_what_stays_out(self):
        path = os.path.join(self.tmp.name, "a.tar.gz")
        backup.make_archive(path)
        with tarfile.open(path) as t:
            names = sorted(m.name for m in t.getmembers())
        self.assertIn("etc/cups/printers.conf", names)
        self.assertIn("etc/cups/ppd/office.ppd", names)
        self.assertIn("etc/printserver/update-repo", names)
        self.assertIn("etc/sane.d/raven-compact-flatfield.txt", names)
        for secret in ("etc/printserver/admin.hash", "etc/printserver/must-change-password", "etc/cups/ssl",
                       "etc/cups/ssl/server.key", "etc/sane.d/avision.conf"):
            self.assertNotIn(secret, names)

    def test_nothing_happens_without_settings(self):
        backup.run()
        self.assertEqual(self.backups(), [])
        os.makedirs(backup.CONFIG_DIR)
        write(backup.CONFIG_DIR + "/run-now", "")
        backup.run()
        self.assertFalse(os.path.exists(backup.CONFIG_DIR + "/run-now"))
        self.assertEqual(backup.read_status()["state"], "error")

    def test_asked_then_nightly_once(self):
        backup.save_settings(self.settings)
        os.makedirs(backup.CONFIG_DIR)
        write(backup.CONFIG_DIR + "/run-now", "")
        backup.run()  # asked
        self.assertFalse(os.path.exists(backup.CONFIG_DIR + "/run-now"))
        status = backup.read_status()
        self.assertEqual(status["state"], "ok", status)
        self.assertIn("Saved printserver-", status["message"])
        [folder] = self.backups()
        self.assertIn("etc/cups/printers.conf", self.archive_names(folder))
        backup.run()  # the nightly one: due, since none ran from the timer yet
        stamp = os.path.join(backup.STATUS_DIR, ".last-nightly")
        self.assertTrue(os.path.exists(stamp))
        with mock.patch.object(backup, "backup_now", side_effect=AssertionError("ran twice in a night")):
            backup.run()

    def test_a_failure_says_so(self):
        backup.save_settings(dict(self.settings, export="/mnt/nope"))
        with self.assertRaises(backup.BackupError):
            backup.run()
        self.assertEqual(backup.read_status()["state"], "error")
        self.assertIn("The backup failed", backup.read_status()["message"])

    def test_restore_puts_back_only_the_setup(self):
        backup.save_settings(self.settings)
        backup.backup_now()
        [folder] = self.backups()
        dest = os.path.join(self.tmp.name, "fetched")
        nfs.fetch_backup(backup.target(backup.load_settings()), folder, dest, prefixes=[backup.PREFIX])
        write(self.root + "/etc/cups/printers.conf", "changed\n")
        os.remove(self.root + "/etc/cups/ppd/office.ppd")
        with mock.patch("subprocess.run"):
            message = backup.restore(os.path.join(dest, backup.ARCHIVE))
        self.assertIn("Restored", message)
        with open(self.root + "/etc/cups/printers.conf") as f:
            self.assertIn("<Printer office>", f.read())
        self.assertTrue(os.path.exists(self.root + "/etc/cups/ppd/office.ppd"))
        with open(self.root + "/etc/printserver/admin.hash") as f:
            self.assertEqual(f.read(), "pbkdf2$secret")  # this server's own password stays

    def test_restore_refuses_other_files(self):
        bad = os.path.join(self.tmp.name, "bad.tar.gz")
        with tarfile.open(bad, "w:gz") as t:
            data = b"x"
            info = tarfile.TarInfo("etc/passwd")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(backup.BackupError, "not a print server backup"):
            backup.restore_archive(bad)
        self.assertFalse(os.path.exists(self.root + "/etc/passwd"))


class Page(Setup):
    """Settings → Backups on the admin page: saving, testing, asking, listing, downloading."""

    def setUp(self):
        super().setUp()
        self.saved = admin.ETC, admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.run
        admin.ETC = backup.ETC
        admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE = (self.tmp.name + "/admin.hash", self.tmp.name + "/must",
                                                             self.tmp.name + "/pw")
        admin.run = lambda args, timeout=30, stdin=None: (0, "", "")
        self.addCleanup(self.restore_admin)
        admin.SESSIONS.drop()
        admin.set_password("abcd")
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), admin.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.cookie = None
        self.assertEqual(self.call("/api/login", {"password": "abcd"})[0], 200)

    def restore_admin(self):
        admin.ETC, admin.HASH_FILE, admin.MUST_CHANGE, admin.PW_FILE, admin.run = self.saved

    def call(self, path, body=None, raw=False):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                code, headers, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            code, headers, data = e.code, e.headers, e.read()
        c = headers.get("Set-Cookie")
        if c:
            self.cookie = c.split(";")[0]
        return (code, headers, data) if raw else (code, json.loads(data or b"{}"))

    def test_needs_sign_in(self):
        self.cookie = None
        self.assertEqual(self.call("/api/backup/settings", self.settings)[0], 401)
        self.assertEqual(self.call("/api/backup/list")[0], 401)

    def test_save_test_ask_list_download(self):
        code, body = self.call("/api/backup/test", dict(self.settings, export="/mnt/nope"))
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        code, body = self.call("/api/backup/test", self.settings)
        self.assertTrue(body["ok"], body)
        self.assertIsNone(backup.load_settings())  # testing saves nothing

        code, body = self.call("/api/backup/settings", dict(self.settings, uid=-1))
        self.assertEqual(code, 400)
        self.assertIn("User id", body["error"])
        self.assertEqual(self.call("/api/backup/run", {})[0], 400)  # nothing saved yet

        self.assertEqual(self.call("/api/backup/settings", self.settings)[0], 200)
        info = self.call("/api/state")[1]["backup"]
        self.assertEqual(info["label"], "127.0.0.1:/mnt/tank/backups/printserver")
        self.assertEqual(self.call("/api/backup/run", {})[0], 200)
        self.assertTrue(os.path.exists(backup.CONFIG_DIR + "/run-now"))  # the page only asks
        self.assertTrue(self.call("/api/state")[1]["backup"]["running"])
        self.assertEqual(self.backups(), [])
        backup.run()  # what printserver-backup.service then does

        backups = self.call("/api/backup/list")[1]["backups"]
        self.assertEqual(len(backups), 1)
        name = backups[0]["name"]
        code, headers, data = self.call("/api/backup/download?name=" + urllib.parse.quote(name, safe=""), raw=True)
        self.assertEqual(code, 200)
        self.assertIn(name + ".tar.gz", headers["Content-Disposition"])
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            self.assertIn("etc/cups/printers.conf", t.getnames())
        self.assertEqual(self.call("/api/backup/download?name=../../etc")[0], 400)

        self.assertEqual(self.call("/api/backup/clear", {})[0], 200)
        self.assertIsNone(self.call("/api/state")[1]["backup"]["settings"])


class BackupFolder(Page):
    """The backup folder the Proxmox host passes in at /backup: used instead of the export while mounted."""

    # Page's own tests are about the NFS export.
    test_save_test_ask_list_download = None
    test_needs_sign_in = None

    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.tmp.name, "backup")
        os.makedirs(self.folder)
        env = mock.patch.dict(os.environ, {"BACKUP_DIR": self.folder, "BACKUP_DIR_MOUNT_CHECK": "0"})
        env.start()
        self.addCleanup(env.stop)

    def made(self):
        d = os.path.join(self.folder, "printserver")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_not_a_mount_is_never_used(self):
        with mock.patch.dict(os.environ, {"BACKUP_DIR_MOUNT_CHECK": ""}):
            self.assertIsNone(backup.load_settings())

    def test_backups_go_there_with_nothing_set(self):
        settings = backup.load_settings()
        self.assertEqual(settings["folder"], os.path.realpath(self.folder))
        old = os.path.join(self.folder, "printserver", "printserver-2020-01-01_00-00-00+0000")
        os.makedirs(old)
        os.makedirs(backup.CONFIG_DIR)
        write(backup.CONFIG_DIR + "/run-now", "")
        backup.run()
        status = backup.read_status()
        self.assertEqual(status["state"], "ok", status)
        [folder] = self.made()
        self.assertNotEqual(folder, os.path.basename(old))  # older than the days kept: removed
        with tarfile.open(os.path.join(self.folder, "printserver", folder, backup.ARCHIVE)) as t:
            self.assertIn("etc/cups/printers.conf", t.getnames())
        self.assertEqual(self.backups(), [])  # nothing on the NFS export
        info = self.call("/api/state")[1]["backup"]
        self.assertEqual(info["label"], os.path.join(os.path.realpath(self.folder), "printserver"))
        backups = self.call("/api/backup/list")[1]["backups"]
        self.assertEqual([b["name"] for b in backups], [folder])
        code, _, data = self.call("/api/backup/download?name=" + urllib.parse.quote(folder, safe=""), raw=True)
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            self.assertIn("etc/cups/printers.conf", t.getnames())

    def test_the_form_keeps_the_saved_export(self):
        backup.save_settings(self.settings)
        self.assertEqual(self.call("/api/backup/settings", {"directory": "print/nightly", "keep_days": 5})[0], 200)
        with open(backup.SETTINGS) as f:
            saved = json.load(f)
        self.assertEqual(saved, dict(self.settings, directory="print/nightly", keep_days=5))
        self.assertEqual(self.call("/api/backup/settings", {"directory": "../out", "keep_days": 5})[0], 400)
        code, body = self.call("/api/backup/test", {"directory": "printserver"})
        self.assertTrue(body["ok"], body)
        self.assertIn("is writable", body["message"])


class BeforeUpdate(Setup):
    def test_a_copy_before_an_update_and_a_failure_doesnt_stop_it(self):
        self.assertEqual(update.backup_to_nfs("v1.0.0", "v1.1.0"), "")  # no export set: nothing
        backup.save_settings(self.settings)
        self.assertEqual(update.backup_to_nfs("v1.0.0", "v1.1.0"), " and on the NFS export")
        self.assertIn("before updating v1.0.0 to v1.1.0", backup.read_status()["message"])
        self.assertEqual(len(self.backups()), 1)
        backup.save_settings(dict(self.settings, export="/mnt/nope"))
        self.assertIn("failed", update.backup_to_nfs("v1.0.0", "v1.1.0"))
        self.assertEqual(backup.read_status()["state"], "error")


if __name__ == "__main__":
    unittest.main()
