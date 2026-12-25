#!/usr/bin/env python3
"""Lets the user printserver manage printers and jobs in cupsd.conf, and nothing more.

  cups_policy.py FILE    adds the user where FILE lacks it; exit status 0 when FILE is
                         fine now, 3 when CUPS would still refuse something the page does

The cupsd.conf this project ships names the user already. This is for one that
was changed by hand, or that a backup from before the user existed puts back:
in each <Limit> that covers an operation the admin page uses, "printserver"
is added to the "Require user ... @SYSTEM" line. The user is not made a member
of lpadmin, CUPS's own administrators, who can also rewrite cupsd.conf.
"""
import os
import re
import shutil
import sys
import tempfile

USER = "printserver"
# What the admin page has CUPS do, beyond what anyone on the network may.
NEEDED = ["CUPS-Add-Modify-Printer", "CUPS-Delete-Printer", "CUPS-Set-Default", "CUPS-Get-Devices",
          "Pause-Printer", "Resume-Printer", "CUPS-Accept-Jobs", "Cancel-Job", "Cancel-Jobs"]
_LIMIT = re.compile(r"^\s*<Limit\s+(.*?)\s*>\s*$", re.I)
_END = re.compile(r"^\s*</Limit>\s*$", re.I)
_REQUIRE = re.compile(r"^(\s*Require\s+user\s+)(.*?)\s*$", re.I)
_POLICY = re.compile(r"^\s*<Policy\s+(\S+?)\s*>\s*$", re.I)


def allow(text):
    """(text with the user added, [operations CUPS would still refuse the user])."""
    lines, out = text.splitlines(), []
    m = [re.match(r"^\s*DefaultPolicy\s+(\S+)", line, re.I) for line in lines]
    wanted = next((x.group(1) for x in m if x), "default").lower()
    needed = {op.lower(): op for op in NEEDED}
    policy, limit = None, None  # which <Policy> and <Limit> a line is in
    state = {}  # operation -> whether the user may, from the <Limit> that covers it
    for line in lines:
        p, start = _POLICY.match(line), _LIMIT.match(line)
        if p:
            policy = p.group(1).lower()
        elif re.match(r"^\s*</Policy>", line, re.I):
            policy = None
        elif start and policy == wanted:
            ops = [o.lower() for o in start.group(1).split()]
            limit = [o for o in ops if o in needed or o == "all"]
            for o in limit:
                state[o] = True  # until a Require line in it says who
        elif _END.match(line):
            limit = None
        req = _REQUIRE.match(line)
        if limit and re.match(r"^\s*Require\s", line, re.I):
            names = req.group(2).split() if req else []
            if "all" in limit and len(limit) == 1:
                state["all"] = USER in names  # never widened: it covers everything else, too
            elif req and USER not in names and "@SYSTEM" in names:
                line = req.group(1) + req.group(2) + " " + USER
            elif USER not in names:
                for o in limit:
                    state[o] = False
        out.append(line)
    missing = [needed[o] for o in needed if not state.get(o, state.get("all", False))]
    return "\n".join(out) + "\n", missing


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    path = argv[1]
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        text = f.read()
    new, missing = allow(text)
    if new.splitlines() != text.splitlines():
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".cupsd.conf.")
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(new)
        shutil.copystat(path, tmp)
        st = os.stat(path)
        os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
        print("%s: the user %s may now manage printers and jobs" % (path, USER))
    if missing:
        print("%s still refuses the user %s: %s" % (path, USER, ", ".join(missing)), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
