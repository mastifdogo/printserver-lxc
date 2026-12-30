"""What still runs as root, and what the admin page can make it do: the fixed
list of restarts, the units, the upgrade from the versions that ran the page as
root (printserver_setup.py), CUPS's policy, and pve-template.sh's update."""
import glob
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, "..")
FILES = os.path.join(REPO, "deploy", "files")
sys.path.insert(0, os.path.join(REPO, "app"))
import cups_policy  # noqa: E402
import printserver_admin as admin  # noqa: E402
import printserver_setup as setup  # noqa: E402
import service_user  # noqa: E402


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class Unit(dict):
    """A unit's [Service] settings: {name: [values]}."""

    def __init__(self, name):
        for line in read(os.path.join(FILES, name)).splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                self.setdefault(k, []).append(v)

    def one(self, key):
        return self.get(key, [None])[-1]


class Restarts(unittest.TestCase):
    """The page creates an empty file with a fixed name; systemd does the rest."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.result = "success"
        self.seen = []
        for k, v in {"ACTION_DIR": self.dir, "run": self.run_program}.items():
            p = mock.patch.object(admin, k, v)
            p.start()
            self.addCleanup(p.stop)

    def run_program(self, args, timeout=30, stdin=None):
        self.assertEqual(args[:2], ["systemctl", "show"])  # it only ever looks
        return 0, "ActiveState=inactive\nResult=%s\n" % self.result, ""

    def systemd(self):
        """Takes requests away as printserver-restart@.path and .service do."""
        end = time.time() + 5
        while time.time() < end and not self.done:
            for name in os.listdir(self.dir):
                path = os.path.join(self.dir, name)
                self.seen.append((name, os.path.getsize(path)))
                os.remove(path)
            time.sleep(0.01)

    def restart(self, units):
        self.done = False
        t = threading.Thread(target=self.systemd)
        t.start()
        try:
            admin.restart(units, pause=0.01)
        finally:
            self.done = True
            t.join()

    def test_asks_with_an_empty_file(self):
        self.restart(["cups"])
        self.restart(admin.RESCAN)
        self.assertEqual(self.seen, [("restart-cups", 0)] + [("restart-" + u, 0) for u in admin.RESCAN])

    def test_a_failed_restart_says_so(self):
        self.result = "exit-code"
        with self.assertRaisesRegex(admin.Refused, "log of cups"):
            self.restart(["cups"])

    def test_nobody_answers(self):
        with self.assertRaisesRegex(admin.Refused, "nothing took the request"):
            admin.restart(["cups"], pickup=0.05, pause=0.01)
        self.assertEqual(os.listdir(self.dir), [])  # nothing left to happen later

    def test_only_the_list(self):
        for unit in ("ssh", "tailscaled", "printserver-admin", "printserver-update", "../x", "cups; reboot", "cups.service", ""):
            with self.assertRaises(admin.Refused):
                admin.restart([unit], pickup=0.05)
        with self.assertRaises(admin.Refused):
            admin.restart(["cups", "ssh"], pickup=0.05)  # all are checked before the first is asked for
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_link_in_the_way_is_not_followed(self):
        target = os.path.join(self.dir, "target")
        os.symlink(target, os.path.join(self.dir, "restart-cups"))
        with self.assertRaises(admin.Refused):
            admin.restart(["cups"], pickup=0.05)
        self.assertFalse(os.path.exists(target))


class Units(unittest.TestCase):
    def test_the_installer_enables_exactly_the_pages_list(self):
        enabled = re.findall(r"printserver-restart@([a-z-]+)\.path", read(os.path.join(REPO, "deploy", "install.sh")))
        self.assertEqual(sorted(enabled), sorted(admin.ACTIONS))

    def test_root_reads_nothing_from_a_request(self):
        u = Unit("printserver-restart@.service")
        self.assertEqual(u["ExecStart"], ["/usr/bin/rm -f /var/lib/printserver/actions/restart-%i",
                                          "/usr/bin/systemctl restart %i.service"])
        self.assertEqual(Unit("printserver-restart@.path")["PathExists"], ["/var/lib/printserver/actions/restart-%i"])

    def test_no_program_loads_code_from_its_users_home(self):
        """Python loads ~/.local/lib/python*/site-packages, and the page's user can write to its
        home. The collecting step runs as that user and may read every file."""
        installer = read(os.path.join(REPO, "deploy", "install.sh"))
        self.assertIn("exec python3 -sE %s/printserver_%s.py", installer)
        self.assertNotRegex(installer, r"exec python3 (?!-sE )")
        self.assertRegex(installer, r"(?m)^umask 022$")
        for name in ("printserver_backup.py", "printserver_update.py", "printserver_raven.py", "printserver_admin.py"):
            self.assertNotRegex(read(os.path.join(REPO, "app", name)), r"\[sys\.executable, (?!\"-sE\")", name)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        site = subprocess.run([sys.executable, "-c", "import site; print(site.getusersitepackages())"],
                              env=dict(os.environ, HOME=home), capture_output=True, text=True).stdout.strip()
        self.assertTrue(site.startswith(home), site)
        os.makedirs(site)
        with open(os.path.join(site, "usercustomize.py"), "w") as f:
            f.write("print('ran code from the home folder')\n")
        env = dict(os.environ, HOME=home, PYTHONPATH=site)
        for flags, ran in (([], True), (["-sE"], False)):
            out = subprocess.run([sys.executable] + flags + ["-c", "pass"], env=env, capture_output=True, text=True).stdout
            self.assertEqual("ran code" in out, ran, flags)

    def test_who_runs_as_what(self):
        for name in ("printserver-admin.service", "printserver-backup.service"):
            u = Unit(name)
            self.assertEqual((u.one("User"), u.one("Group")), ("printserver", "printserver"), name)
            self.assertFalse([c for c in u["ExecStart"] + u.get("ExecStartPre", []) if c[0] in "+!"], name)
            self.assertEqual(u.one("CapabilityBoundingSet"), "CAP_NET_BIND_SERVICE", name)  # the NFS export's
        self.assertEqual(Unit("printserver-restart@.service").one("CapabilityBoundingSet"), "")
        collect = Unit("printserver-backup-collect.service")
        self.assertEqual((collect.one("User"), collect.one("Group")), ("printserver", "printserver"))
        for key in ("CapabilityBoundingSet", "AmbientCapabilities"):
            self.assertEqual(collect[key], ["CAP_DAC_READ_SEARCH"])  # reads root's settings, writes nothing of root's
        self.assertFalse([c for c in collect["ExecStart"] if c[0] in "+!"])
        self.assertEqual(collect.one("PrivateNetwork"), "yes")
        # It sees neither the NAS nor anything its own user can write (that user's home included).
        self.assertEqual(collect.one("InaccessiblePaths").split(), ["-/backup", "-/var/lib/printserver"])
        self.assertNotIn("ReadWritePaths", collect)

    def test_hardened(self):
        for name in ("printserver-admin.service", "printserver-backup.service", "printserver-backup-collect.service",
                     "printserver-restart@.service"):
            u = Unit(name)
            # strict and a ReadWritePaths= for /backup keep a unit from starting when that mount is gone.
            strict = name not in ("printserver-admin.service", "printserver-backup.service")
            for key, value in (("NoNewPrivileges", "yes"), ("ProtectSystem", "strict" if strict else "full"), ("ProtectHome", "yes")):
                self.assertEqual(u.one(key), value, name)
            self.assertNotIn("/backup", " ".join(u.get("ReadWritePaths", [])).split(), name)
            self.assertNotIn("-/backup", " ".join(u.get("ReadWritePaths", [])).split(), name)

    def test_the_cups_login_does_not_open_ssh(self):
        self.assertIn("\nDenyUsers admin\n", read(os.path.join(FILES, "sshd-printserver.conf")))
        self.assertIn("sshd-printserver.conf\" /etc/ssh/sshd_config.d/printserver.conf\n", read(os.path.join(REPO, "deploy/install.sh")))

    def test_only_caddy_can_reconfigure_caddy(self):
        """Its default admin address, 127.0.0.1:2019, would let any program in here do it."""
        tls = read(os.path.join(REPO, "deploy/files/printserver-tls"))
        self.assertIn("ADMIN_SOCKET=/run/caddy-$APP/admin.sock\n", tls)
        self.assertIn("\n\tadmin unix/$ADMIN_SOCKET\n", tls)
        u = Unit("caddy-printserver.conf")
        self.assertEqual((u.one("RuntimeDirectory"), u.one("RuntimeDirectoryMode")), ("caddy-printserver", "0700"))

    def test_nothing_in_the_container_starts_an_update(self):
        self.assertEqual(glob.glob(FILES + "/printserver-update*"), [])
        for path in glob.glob(FILES + "/*") + [os.path.join(REPO, "deploy/lxc-template/printserver-firstboot.sh")]:
            for line in read(path).splitlines():
                if not line.lstrip().startswith("#"):
                    self.assertNotRegex(line, r"(Exec\w+=|Unit=).*printserver-update|run-now.*update", path)

    def test_the_page_starts_no_root_program(self):
        source = read(os.path.join(REPO, "app", "printserver_admin.py"))
        self.assertNotRegex(source, r'"(sudo|su|pkexec|runuser)"')
        self.assertEqual(set(re.findall(r'"systemctl", "([a-z-]+)"', source)), {"is-active", "show"})


class Upgrade(unittest.TestCase):
    """printserver_setup.py on a scratch root, as the user who runs the tests."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.lib = self.root + "/usr/local/lib/printserver"
        self.admin = self.root + "/var/lib/printserver/admin"
        for d in ("root", "etc/sane.d", "etc/printserver", "usr/local/lib/printserver", "var/lib/printserver"):
            os.makedirs(os.path.join(self.root, d))
        for target, k, v in ((setup, "ROOT", self.root), (setup, "UID", os.getuid()), (setup, "GID", os.getgid()),
                             (service_user, "call", lambda fn, *a: fn(*a)), (setup, "log", lambda m: None)):
            p = mock.patch.object(target, k, v)
            p.start()
            self.addCleanup(p.stop)

    def old_install(self):
        write(self.root + "/etc/printserver/admin.hash", "hash 1\n")
        write(self.root + "/etc/printserver/api-tokens.json", "{}")
        write(self.root + "/etc/printserver/outside-auth.conf", "GATEWAY_IP=1.2.3.4\n")
        write(self.root + "/etc/printserver/github-token", "secret")
        write(self.root + "/etc/sane.d/raven-compact-flatfield.txt", "calibration\n")
        write(self.root + "/var/lib/printserver/backup-status/status.json", "{}")

    def new_lib(self):
        write(self.lib + "/service_user.py", "")

    def test_files_move_and_the_originals_wait_for_the_next_update(self):
        self.old_install()
        setup.migrate(self.lib)
        for _ in range(2):  # twice: an install that was cut short starts over
            self.assertEqual(sorted(os.listdir(self.admin)), ["admin.hash", "api-tokens.json"])
            self.assertEqual(read(self.admin + "/admin.hash"), "hash 1\n")
            self.assertEqual(stat.S_IMODE(os.stat(self.admin).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(self.admin + "/admin.hash").st_mode), 0o600)
            self.assertTrue(os.path.exists(self.root + "/etc/printserver/admin.hash"))  # for going back
            setup.migrate(self.lib)
        self.assertEqual(stat.S_IMODE(os.stat(self.root + "/etc/printserver/outside-auth.conf").st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(os.stat(self.root + "/var/lib/printserver/actions").st_mode), 0o770)
        link = self.root + "/etc/sane.d/raven-compact-flatfield.txt"
        self.assertEqual(os.readlink(link), "/var/lib/printserver/calibration/raven-compact-flatfield.txt")
        self.assertEqual(read(self.root + os.readlink(link)), "calibration\n")
        self.new_lib()
        write(self.admin + "/admin.hash", "hash 2\n")  # changed on the page since
        for _ in range(2):
            setup.migrate(self.lib)
            self.assertEqual(read(self.admin + "/admin.hash"), "hash 2\n")
            self.assertEqual(sorted(os.listdir(self.root + "/etc/printserver")), ["github-token", "outside-auth.conf"])
        self.assertEqual(read(self.root + os.readlink(link)), "calibration\n")

    def test_after_going_back_the_old_versions_files_count(self):
        self.old_install()
        write(self.root + "/root/printserver-admin-password", "generated\n")
        setup.migrate(self.lib)
        self.assertEqual(sorted(os.listdir(self.admin)),
                         ["admin.hash", "api-tokens.json", "initial-password", "must-change-password"])
        # The old version is put back, and there the admin chooses a password and calibrates again.
        write(self.root + "/etc/printserver/admin.hash", "hash 3\n")
        os.remove(self.root + "/root/printserver-admin-password")
        link = self.root + "/etc/sane.d/raven-compact-flatfield.txt"
        os.remove(link)
        write(link, "again\n")
        setup.migrate(self.lib)
        self.assertEqual(sorted(os.listdir(self.admin)), ["admin.hash", "api-tokens.json"])
        self.assertEqual(read(self.admin + "/admin.hash"), "hash 3\n")
        self.assertEqual(read(self.root + os.readlink(link)), "again\n")

    def test_a_new_container(self):
        self.new_lib()
        setup.migrate(self.lib)
        self.assertEqual(os.listdir(self.admin), [])
        self.assertTrue(os.path.islink(self.root + "/etc/sane.d/raven-compact-fringe.txt"))

    def test_the_originals_stay_while_the_new_page_has_no_password(self):
        self.old_install()
        self.new_lib()
        setup.migrate(self.lib)
        self.assertTrue(os.path.exists(self.root + "/etc/printserver/admin.hash"))

    def test_the_id_is_taken(self):
        class Entry:
            pw_uid = gr_gid = 990
            pw_name = gr_name = "someone"
        missing = mock.Mock(side_effect=KeyError)
        with mock.patch.multiple("pwd", getpwnam=missing, getpwuid=lambda n: Entry), \
                self.assertRaisesRegex(setup.SetupError, "belongs to someone"):
            setup.check_ids()
        Entry.pw_uid = 995
        with mock.patch.multiple("pwd", getpwnam=lambda n: Entry, getpwuid=missing), \
                self.assertRaisesRegex(setup.SetupError, "with the id 995"):
            setup.check_ids()


class CupsPolicy(unittest.TestCase):
    def test_ours_names_the_user_and_only_where_needed(self):
        text = read(os.path.join(FILES, "cupsd.conf"))
        self.assertEqual(cups_policy.allow(text), (text, []))
        conf = text[text.index("<Location /admin/conf>"):text.index("<Policy")]
        self.assertNotIn("printserver", conf)  # not CUPS's own settings or logs

    def test_one_changed_by_hand(self):
        text = read(os.path.join(FILES, "cupsd.conf")).replace(" printserver\n", "\n").replace("LogLevel warn", "LogLevel debug")
        new, missing = cups_policy.allow(text)
        self.assertEqual(missing, [])
        self.assertEqual(new.count(" printserver\n"), 3)
        self.assertEqual(new.replace(" printserver\n", "\n"), text)  # nothing else is touched
        self.assertEqual(cups_policy.allow(new), (new, []))

    def test_says_what_is_still_refused(self):
        limit = "<Policy default>\n<Limit CUPS-Add-Modify-Printer>\nRequire user alice\n</Limit>\n<Limit All>\n</Limit>\n</Policy>\n"
        self.assertEqual(cups_policy.allow(limit), (limit, ["CUPS-Add-Modify-Printer"]))
        everything = "<Policy default>\n<Limit All>\nRequire user @SYSTEM\n</Limit>\n</Policy>\n"
        self.assertEqual(cups_policy.allow(everything), (everything, cups_policy.NEEDED))  # never let into all of it


@unittest.skipUnless(os.geteuid() == 0, "needs root, as on the Proxmox host")
class FromTheHost(unittest.TestCase):
    """pve-template.sh update, with a pct that only says what it was asked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        os.chmod(self.dir, 0o755)
        self.nas = self.dir + "/nas"
        write(self.nas + "/printserver/one/a.tar.gz", "x")
        write(self.dir + "/pct", """#!/bin/sh
case $1 in
config) printf 'unprivileged: 1\\nmp0: %s,mp=/backup\\n' "${FOLDER:-%s}" ;;
status) echo "status: ${STATUS:-running}" ;;
exec) echo "$*" >>%s/log; exit ${FAIL:-0} ;;
esac
""" % ("%s", self.nas, self.dir))
        os.chmod(self.dir + "/pct", 0o755)

    def call(self, *args, **env):
        return subprocess.run(["sh", os.path.join(REPO, "deploy", "pve-template.sh")] + list(args), capture_output=True, text=True,
                              env=dict(os.environ, PATH=self.dir + ":" + os.environ["PATH"], **env))

    def test_runs_the_updater_and_says_what_the_nas_needs(self):
        p = self.call("update", "105")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(read(self.dir + "/log"), "exec 105 -- /usr/local/sbin/printserver-update install\n")
        self.assertIn("backup 105 %s && pct reboot 105\n" % self.nas, p.stdout)
        # Passed in through the host's own mount: nothing left to do.
        self.assertNotIn("old way", self.call("update", "105", FOLDER="/run/nas-share/105-backup").stdout)

    def test_the_token_is_not_written_through_a_link(self):
        """A stopped container's own files decide where /etc leads."""
        root = "/var/lib/lxc/999999105/rootfs"
        os.makedirs(root)
        self.addCleanup(shutil.rmtree, os.path.dirname(root))
        os.makedirs(self.dir + "/host-etc")
        os.symlink(self.dir + "/host-etc", root + "/etc")
        p = self.call("token", "999999105", STATUS="stopped", GITHUB_TOKEN="ghp_" + "a" * 36)
        self.assertIn("could not write the token", p.stderr)
        self.assertEqual(os.listdir(self.dir + "/host-etc"), [])
        os.remove(root + "/etc")
        os.makedirs(root + "/etc")
        p = self.call("token", "999999105", STATUS="stopped", GITHUB_TOKEN="ghp_" + "a" * 36)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.stat(root + "/etc/printserver/github-token").st_mode & 0o777, 0o600)

    def test_failures(self):
        self.assertIn("did not go through", self.call("update", "105", FAIL="1").stderr)
        self.assertIn("not running", self.call("update", "105", STATUS="stopped").stderr)
        self.assertIn("usage", self.call("update", "105;id").stderr)


if __name__ == "__main__":
    unittest.main()
