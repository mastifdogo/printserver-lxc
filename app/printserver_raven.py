"""The Raven Compact (an Avision sheet-fed scanner, USB 0638:3200): calibration
from the admin page.

The scanner works through a rebuilt SANE avision backend (deploy/raven). Its
sensor reads darker toward the ends and reads red and blue a fraction of a
line away from green, and its firmware offers no calibration data, so the
backend corrects scans with two profiles made here:

  brightness and colour balance   four scans of a blank white sheet
  colour fringes                  one scan of a text page per resolution

The scanner takes one sheet at a time, so every scan is one press of a
button. The profiles go to this page's calibration folder; links in
/etc/sane.d (made by the installer) are where the backend finds them for every
user, AirSane's included.
"""
import math
import os
import struct
import subprocess
import sys
import threading
import time
import zlib

STATE = os.environ.get("PRINTSERVER_STATE", "/var/lib/printserver")
SHARE = os.environ.get("PRINTSERVER_SHARE", "/usr/local/share/printserver")
PROFILES = os.path.join(STATE, "calibration")
TOOLS = os.environ.get("PRINTSERVER_RAVEN_TOOLS") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "raven")
WORK = os.path.join(STATE, "raven")
USB_ID = "0638:3200"
FLAT_DPI = 150
FLAT_STEPS = ["warmup", "color1", "color2", "gray"]
FRINGE_DPIS = [150, 300, 600]
SCAN_TIMEOUT = 180

_lock = threading.Lock()


class RavenError(Exception):
    pass


def flat_file():
    return os.path.join(PROFILES, "raven-compact-flatfield.txt")


def fringe_file():
    return os.path.join(PROFILES, "raven-compact-fringe.txt")


def backend_version():
    try:
        with open(os.path.join(SHARE, "raven-backend")) as f:
            return f.read().strip()
    except OSError:
        return ""


def connected():
    try:
        return subprocess.run(["lsusb", "-d", USB_ID], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _mtime(path):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(path)))
    except OSError:
        return None


def fringe_entries(path=None):
    out = []
    try:
        with open(path or fringe_file()) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 3 and not line.startswith("#"):
                    dpi, red, blue = (float(p) for p in parts)
                    if all(math.isfinite(v) for v in (dpi, red, blue)):  # "nan" is no JSON a browser reads
                        out.append({"dpi": dpi, "red": red, "blue": blue})
    except (OSError, ValueError):
        pass
    return out


def status():
    done = [s for s in FLAT_STEPS if os.path.exists(os.path.join(WORK, s + ".pnm"))]
    return {
        "backend": backend_version(),
        "connected": connected(),
        "flatfield": _mtime(flat_file()),
        "fringe": fringe_entries(),
        "fringe_made": _mtime(fringe_file()),
        "flat_steps": FLAT_STEPS,
        "flat_done": done,
        "flat_next": next((s for s in FLAT_STEPS if s not in done), None),
        "fringe_dpis": FRINGE_DPIS,
        "preview": _mtime(os.path.join(WORK, "preview.png")),
    }


# --- images -----------------------------------------------------------------------

def read_pnm(path):
    """(width, height, channels, pixel bytes) of an 8-bit binary PGM/PPM."""
    with open(path, "rb") as f:
        data = f.read()
    fields, pos = [], 0
    try:
        while len(fields) < 4:
            while data[pos:pos + 1].isspace():
                pos += 1
            if data[pos:pos + 1] == b"#":
                pos = data.index(b"\n", pos) + 1
                continue
            end = pos
            while end < len(data) and not data[end:end + 1].isspace():
                end += 1
            fields.append(data[pos:end])
            pos = end
        width, height, maxval = int(fields[1]), int(fields[2]), int(fields[3])
    except (ValueError, IndexError):
        raise RavenError("The scanner sent no picture.")
    if fields[0] not in (b"P5", b"P6") or maxval != 255 or width < 1 or height < 1:
        raise RavenError("The scanner sent a picture this page can't read.")
    channels = 3 if fields[0] == b"P6" else 1
    px = data[pos + 1:pos + 1 + width * height * channels]
    if len(px) < width * height * channels:
        raise RavenError("The scan was cut short. Feed the sheet again.")
    return width, height, channels, px


def page_stats(path):
    """How bright the sheet is, and how much of it is sharp edges (text,
    lines, pictures): a blank sheet has almost none. Shading that changes
    slowly across the page, which is what calibration measures, is not
    counted."""
    width, height, channels, px = read_pnm(path)
    stride = width * channels
    step_x = max(1, width // 400) * channels
    rows = range(0, height, max(1, height // 300))
    levels, edges, pairs = [], 0, 0
    for y in rows:
        line = px[y * stride + (1 if channels == 3 else 0):(y + 1) * stride:step_x]  # green, or gray
        if not line:
            continue
        mean = sum(line) / len(line)
        levels.append(mean)
        if mean < 40:
            continue  # past the end of the sheet
        for a, b in zip(line, line[1:]):
            pairs += 1
            if abs(a - b) > 40:
                edges += 1
    levels.sort()
    return {"width": width, "height": height, "color": channels == 3,
            "brightness": levels[len(levels) // 2] if levels else 0,
            "edges": edges / pairs if pairs else 0.0}


def check_blank(path, want_color):
    s = page_stats(path)
    if s["color"] != want_color:
        raise RavenError("The scanner answered in the wrong colour mode. Try this step again.")
    if s["height"] < 200 or s["brightness"] < 60:
        raise RavenError("That scan is nearly black: no sheet went through, or it was not white. "
                         "Feed the blank white sheet and try again.")
    if s["edges"] > 0.004:
        raise RavenError("That sheet is not blank (text or marks were found). "
                         "Use a clean, plain white sheet that covers the full width.")
    return s


def write_png(path, width, height, channels, px, max_width=900):
    """A small preview, with nothing but the standard library."""
    k = max(1, -(-width // max_width))
    stride = width * channels
    out_w = len(range(0, width, k))
    raw = bytearray()
    for y in range(0, height, k):
        row = px[y * stride:(y + 1) * stride]
        raw.append(0)
        if channels == 3:
            small = bytearray(out_w * 3)
            small[0::3], small[1::3], small[2::3] = row[0::3 * k], row[1::3 * k], row[2::3 * k]
            raw += small
        else:
            raw += row[::k]
    out_h = len(range(0, height, k))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    head = struct.pack(">IIBBBBB", out_w, out_h, 8, 2 if channels == 3 else 0, 0, 0, 0)
    with open(path + ".new", "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))
    os.replace(path + ".new", path)


# --- scanning ---------------------------------------------------------------------

def scan_env(flatfield=True, fringe=True):
    env = dict(os.environ)
    # Only the avision backend: quicker, and no other backend can get in the way.
    conf = os.path.join(SHARE, "raven-sane.d")
    if os.path.isdir(conf):
        env["SANE_CONFIG_DIR"] = conf
    if not flatfield:
        env["RAVEN_FLATFIELD"] = "off"
    if not fringe:
        env["RAVEN_FRINGE"] = "off"
    return env


def scan(path, mode, dpi, flatfield=True, fringe=True):
    """One sheet through the scanner, into a PNM file."""
    if not backend_version():
        raise RavenError("This server has no Raven driver. Install the latest update.")
    if not connected():
        raise RavenError("The Raven Compact is not connected. Switch its Wi-Fi off, plug it in by USB "
                         "and press \"Rescan devices\".")
    os.makedirs(WORK, mode=0o700, exist_ok=True)
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as out:
            p = subprocess.run(["scanimage", "--mode", mode, "--resolution", str(dpi), "--format=pnm"],
                               stdout=out, stderr=subprocess.PIPE, timeout=SCAN_TIMEOUT,
                               env=scan_env(flatfield, fringe))
    except subprocess.TimeoutExpired:
        _remove(tmp)
        raise RavenError("The scanner did not finish in %d seconds." % SCAN_TIMEOUT)
    except OSError:
        raise RavenError("scanimage is not installed.")
    if p.returncode != 0 or os.path.getsize(tmp) < 100:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        _remove(tmp)
        reason = err[-1] if err else "no picture came back"
        if "no SANE devices" in reason or "Invalid argument" in reason or "open of device" in reason:
            reason += ". Is the scanner's Wi-Fi off and a sheet in the feeder?"
        raise RavenError("The scan failed: " + reason)
    os.replace(tmp, path)


def _remove(*paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


def _tool(name, args):
    try:
        p = subprocess.run([sys.executable, "-sE", os.path.join(TOOLS, name)] + args, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        raise RavenError("%s did not finish in ten minutes." % name)
    text = (p.stdout + p.stderr).strip()
    if p.returncode != 0:
        raise RavenError(text.splitlines()[-1] if text else "%s failed" % name)
    return text


def _locked(fn):
    def wrapper(*a, **kw):
        if not _lock.acquire(blocking=False):
            raise RavenError("The scanner is busy with another scan.")
        try:
            return fn(*a, **kw)
        finally:
            _lock.release()
    return wrapper


@_locked
def flat_step(step):
    """One blank-sheet scan; after the last, the profile is made."""
    done = [s for s in FLAT_STEPS if os.path.exists(os.path.join(WORK, s + ".pnm"))]
    expected = next((s for s in FLAT_STEPS if s not in done), None)
    if step != expected:
        raise RavenError("That is not the next step. Reload the page.")
    path = os.path.join(WORK, step + ".pnm")
    gray = step == "gray"
    scan(path, "Gray" if gray else "Color", FLAT_DPI, flatfield=False)
    try:
        check_blank(path, want_color=not gray)
    except RavenError:
        _remove(path)
        raise
    if step != FLAT_STEPS[-1]:
        return {"finished": False}
    files = [os.path.join(WORK, s + ".pnm") for s in FLAT_STEPS[1:]]  # the warm-up scan is thrown away
    try:
        report = _tool("make-flatfield.py", ["--resolution", str(FLAT_DPI), "-o", flat_file() + ".new"] + files)
        os.chmod(flat_file() + ".new", 0o644)
        os.replace(flat_file() + ".new", flat_file())
    finally:
        _remove(*[os.path.join(WORK, s + ".pnm") for s in FLAT_STEPS])
    return {"finished": True, "report": report.replace(flat_file() + ".new", flat_file())}


@_locked
def fringe_step(dpi):
    if dpi not in FRINGE_DPIS:
        raise RavenError("Unknown resolution.")
    path = os.path.join(WORK, "fringe-%d.pnm" % dpi)
    try:
        scan(path, "Color", dpi, fringe=False)
        report = _tool("measure-color-fringe.py", [path, "--save", "--resolution", str(dpi), "-o", fringe_file()])
        os.chmod(fringe_file(), 0o644)
    finally:
        _remove(path)
    return {"finished": True, "report": report}


@_locked
def preview():
    """A small colour scan with the corrections on, to look at."""
    path = os.path.join(WORK, "preview.pnm")
    try:
        scan(path, "Color", 100)
        write_png(os.path.join(WORK, "preview.png"), *read_pnm(path))
    finally:
        _remove(path)
    return {"finished": True}


def restart_flat():
    _remove(*[os.path.join(WORK, s + ".pnm") for s in FLAT_STEPS])


def reset(what):
    if what == "flatfield":
        _remove(flat_file())
        restart_flat()
    elif what == "fringe":
        _remove(fringe_file())
    else:
        raise RavenError("Unknown profile.")
