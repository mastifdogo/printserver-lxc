"""Backups to an NFS export (NFSv4.2), against the fake server in fake_nfs.py.
Ported from Ledger's nfs.test.ts (mastifdogo/Bookeeping)."""
import os
import random
import socket
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nfs_client as nfs  # noqa: E402
from fake_nfs import start_fake_nfs  # noqa: E402


class FakeServer(unittest.TestCase):
    """Each test gets its own fake NFS server(s) in a scratch directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.servers = []
        self.addCleanup(lambda: [s.close() for s in self.servers])
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        reserved = mock.patch.object(nfs, "_reserved_ports", None)
        reserved.start()
        self.addCleanup(reserved.stop)

    def make(self, minor=2, secure=False, sub="a"):
        root = Path(self.tmp.name) / sub
        exp = root / "server" / "mnt" / "tank" / "backups"
        work = root / "work"
        exp.mkdir(parents=True)
        work.mkdir()
        srv = start_fake_nfs(str(root / "server"), minor, secure)
        self.servers.append(srv)
        os.environ["NFS_CLIENT_PORT"] = str(srv.port)
        t = nfs.Target("127.0.0.1", "/mnt/tank/backups", "dms/nightly", 3000, 3001, keep_days=30)
        return exp, work, srv, t


class Settings(unittest.TestCase):
    def test_settings_are_checked(self):
        good = dict(server="truenas.local", export="/mnt/tank/backups/", directory="dms", uid=1000, gid=1000,
                    keep_days=7)
        t, errors = nfs.check_target(**good)
        self.assertEqual(errors, {})
        self.assertEqual(t.export, "/mnt/tank/backups")
        self.assertEqual(nfs.label(t), "truenas.local:/mnt/tank/backups/dms")
        for bad in ({"export": "tank/backups"}, {"server": "bad host!"}, {"directory": "../up"}, {"uid": -1},
                    {"gid": 1.5}, {"keep_days": 0}):
            _, errors = nfs.check_target(**{**good, **bad})
            self.assertTrue(errors, bad)
        t, errors = nfs.check_target("nas", "/", "")
        self.assertEqual(errors, {})
        self.assertEqual(nfs.label(t), "nas:/")

    def test_folder_names(self):
        at = datetime(2026, 11, 11, 20, 30, 0, tzinfo=timezone(timedelta(hours=-6)))
        name = nfs.backup_folder_name("dms", at)
        self.assertEqual(name, "dms-2026-11-11_20-30-00-0600")
        self.assertEqual(nfs.folder_time(name), at.timestamp())
        self.assertIsNone(nfs.folder_time(name, ["wiki"]))
        self.assertIsNone(nfs.folder_time("dms-2026-13-40_00-00-00+0000"))
        self.assertIsNone(nfs.folder_time(".dms-2026-11-11_20-30-00-0600.tmp"))
        self.assertIsNone(nfs.folder_time(name + "\n"))  # a name ends where it ends
        self.assertIsNone(nfs.SAFE_NAME.match("backup.tar.gz\n"))


class Protocol(FakeServer):
    def test_write_list_fetch_and_remove(self):
        exp, work, srv, t = self.make()

        ok, message, free = nfs.test_target(t)
        self.assertTrue(ok, message)
        self.assertRegex(message, r"127\.0\.0\.1:/mnt/tank/backups/dms/nightly is writable; [\d.]+ GiB free")
        self.assertEqual(os.listdir(exp / "dms" / "nightly"), [])  # the probe is gone
        self.assertIn(3000, srv.uids)

        ok, message, _ = nfs.test_target(nfs.Target("127.0.0.1", "/mnt/nope", "x"))
        self.assertFalse(ok)
        self.assertIn("no export /mnt/nope on the server", message)

        # A file bigger than one WRITE (the fake allows about 4 KiB) and a folder tree, then read back.
        big = bytes((i * 7) % 251 for i in range(50_000))
        src = work / "big.bin"
        src.write_bytes(big)
        with nfs.connect("127.0.0.1", t.export, 1, 1) as c:
            d = c.mkdirp("dms/nightly")
            f = c.mkdir(d, "dms-2026-11-11_02-30-00+0000")
            c.upload(f, "dms.dump", str(src))
            sub = c.mkdir(f, "files")
            c.upload(sub, "a.pdf", str(src))
            c.upload(f, "dms.dump", str(src))  # uploading again replaces the file rather than growing it
            old = c.mkdir(d, "dms-2026-10-01_02-30-00+0000")
            c.upload(old, "dms.dump", str(src))
            for i in range(5):
                c.upload(d, f"note-{i}.txt", str(src))  # paging in READDIR
            self.assertEqual(len(c.readdir(d)), 7)
            c.remove_tree(d, "dms-2026-10-01_02-30-00+0000")
            c.remove_tree(d, "missing")  # nothing to do
            self.assertIsNone(c.lookup(d, "missing"))
            self.assertEqual(c.mkdir(d, "dms-2026-11-11_02-30-00+0000"), f)  # an existing folder is found
            with self.assertRaisesRegex(nfs.NfsError, "exists and is not a folder"):
                c.mkdir(d, "note-0.txt")
        self.assertEqual((exp / "dms/nightly/dms-2026-11-11_02-30-00+0000/dms.dump").read_bytes(), big)

        lst = nfs.list_backups(t)
        self.assertEqual([(b["name"], b["size_bytes"]) for b in lst], [("dms-2026-11-11_02-30-00+0000", 2 * len(big))])
        self.assertTrue(lst[0]["modified_at"].endswith("Z"))

        dest = work / "restore"
        nfs.fetch_backup(t, "dms-2026-11-11_02-30-00+0000", str(dest))
        self.assertEqual((dest / "dms.dump").read_bytes(), big)
        self.assertEqual((dest / "files" / "a.pdf").read_bytes(), big)
        with self.assertRaisesRegex(nfs.NfsError, "no longer on"):
            nfs.fetch_backup(t, "dms-2026-01-01_00-00-00+0000", str(dest))
        with self.assertRaisesRegex(nfs.NfsError, "not a backup folder"):
            nfs.fetch_backup(t, "../etc", str(dest))
        # Every session was ended.
        self.assertGreaterEqual(srv.sessions["created"], 5)
        self.assertEqual(srv.sessions["destroyed"], srv.sessions["created"])

    def test_save_backup_renames_and_prunes(self):
        exp, work, srv, t = self.make()
        t.keep_days = 7
        big = os.urandom(20_000)
        (work / "dms.dump").write_bytes(big)
        (work / "doc.pdf").write_bytes(b"pdf")
        now = datetime(2026, 12, 13, 2, 30, tzinfo=UTC)
        nightly = exp / "dms" / "nightly"
        nightly.mkdir(parents=True)
        (nightly / "dms-2026-11-01_02-30-00+0000").mkdir()  # older than 7 days: removed
        (nightly / "dms-2026-12-10_02-30-00+0000").mkdir()  # kept
        (nightly / "wiki-2026-11-01_02-30-00+0000").mkdir()  # another app's: kept with prefixes
        (nightly / "keep-me").mkdir()  # not a backup: kept
        (nightly / ".dms-2026-12-13_02-30-00+0000.tmp").mkdir()  # a failed run's leftovers: replaced

        folder = nfs.backup_folder_name("dms", now)
        msg = nfs.save_backup(t, folder, [(str(work / "dms.dump"), "dms.dump"),
                                          (str(work / "doc.pdf"), "files/2026/doc.pdf")],
                              prefixes=["dms"], now=now.timestamp())
        self.assertEqual(msg, "Saved dms-2026-12-13_02-30-00+0000 to 127.0.0.1:/mnt/tank/backups/dms/nightly; "
                              "removed 1 older than 7 days.")
        self.assertEqual(sorted(os.listdir(nightly)), ["dms-2026-12-10_02-30-00+0000", "dms-2026-12-13_02-30-00+0000",
                                                       "keep-me", "wiki-2026-11-01_02-30-00+0000"])
        self.assertEqual((nightly / folder / "dms.dump").read_bytes(), big)
        self.assertEqual((nightly / folder / "files/2026/doc.pdf").read_bytes(), b"pdf")
        # Again in the same second: replaces the first.
        nfs.save_backup(t, folder, [(str(work / "doc.pdf"), "doc.pdf")], prefixes=["dms"], now=now.timestamp())
        self.assertEqual(os.listdir(nightly / folder), ["doc.pdf"])
        self.assertEqual([b["name"] for b in nfs.list_backups(t, ["dms"])], [folder, "dms-2026-12-10_02-30-00+0000"])
        with self.assertRaisesRegex(nfs.NfsError, "not a usable file name"):
            nfs.save_backup(t, folder, [(str(work / "doc.pdf"), "../x")])

    def test_permission_denied_says_who_owns_the_folder(self):
        exp, work, srv, t = self.make()
        nightly = exp / "dms" / "nightly"
        nightly.mkdir(parents=True)
        os.chmod(nightly, 0o755)
        srv.read_only.add(str(nightly))
        if os.geteuid() == 0:
            os.chown(nightly, 1234, 1234)
        st = os.stat(nightly)
        ok, message, _ = nfs.test_target(t, app="DMS")
        self.assertFalse(ok)
        self.assertIn("permission denied", message)
        self.assertIn(f"/mnt/tank/backups/dms/nightly belongs to {st.st_uid}:{st.st_gid} (mode 755)", message)
        self.assertIn("DMS writes as uid 3000, gid 3001", message)
        self.assertIn(f"Mapall User and Mapall Group to {st.st_uid} and {st.st_gid}", message)
        (work / "a").write_bytes(b"a")
        with self.assertRaisesRegex(nfs.NfsError, r"creating \.dms-.*permission denied.*Mapall"):
            nfs.save_backup(t, nfs.backup_folder_name("dms"), [(str(work / "a"), "a")], app="DMS")

    def test_a_server_without_nfs_42(self):
        _, _, _, t = self.make(minor=1)
        ok, message, _ = nfs.test_target(t)
        self.assertFalse(ok)
        self.assertIn("doesn't offer NFS 4.2", message)

    def test_a_server_that_isnt_there(self):
        _, _, _, t = self.make()
        os.environ["NFS_CLIENT_PORT"] = "1"  # nothing listens on port 1
        ok, message, _ = nfs.test_target(t)
        self.assertFalse(ok)
        self.assertIn("refused the connection", message)
        with self.assertRaises(nfs.NfsError):
            nfs.list_backups(t)

    def test_connects_from_a_reserved_port(self):
        _, _, srv, t = self.make(secure=True)
        if not _can_bind_reserved():
            ok, message, _ = nfs.test_target(t)
            self.assertFalse(ok)
            self.assertRegex(message, r"not permitted.*CAP_NET_BIND_SERVICE")
            return
        ok, message, _ = nfs.test_target(t)
        self.assertTrue(ok, message)
        self.assertNotIn("ordinary port", message)
        self.assertTrue(srv.ports and all(665 <= p <= 1023 for p in srv.ports), srv.ports)
        self.assertIs(nfs.used_reserved_port(), True)

    def test_without_a_reserved_port(self):
        _, _, srv, t = self.make(secure=True)
        os.environ["NFS_CLIENT_RESERVED_PORT"] = "0"
        ok, message, _ = nfs.test_target(t)
        self.assertFalse(ok)
        self.assertRegex(message, r"not permitted.*allow non-root mounts on the NAS")
        self.assertTrue(all(p >= 1024 for p in srv.ports))
        # A server that allows non-root mounts takes it, and the test says so.
        _, _, _, t2 = self.make(sub="b")
        os.environ["NFS_CLIENT_RESERVED_PORT"] = "0"
        ok, message, _ = nfs.test_target(t2, app="DMS")
        self.assertTrue(ok, message)
        self.assertRegex(message, r"DMS connected from an ordinary port.*non-root mounts")


def _can_bind_reserved():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    c = socket.socket()
    try:
        c.bind(("0.0.0.0", 1000 + random.randrange(23)))
        c.connect(srv.getsockname())
        return True
    except OSError as e:
        return e.errno == 98  # EADDRINUSE: allowed, just taken
    finally:
        c.close()
        srv.close()


if __name__ == "__main__":
    unittest.main()
