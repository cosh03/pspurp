"""The PC side of pspurp-link (Linux): the bundled relay ``usbhostfs_pc`` and the one-time USB permission rule.

``ensure_relay()`` starts the bundled relay (``pspurp/bin/usbhostfs_pc``, our fork with the transfer tunnel on
TCP 10008) when none runs; a relay that already runs (any tool's, e.g. the developer's psplink-host/devhost.sh) is
used as it is and never stopped by us. ``stop_relay()`` (app exit) ends only the one this process started.
Windows / macOS: nothing here starts anything (0.5: USB storage mode only).

USB access: the PSP's link device (054c:01c9) needs a udev rule for a normal user to open it.
``usb_setup_needed()`` says when (the link is on the bus, its device node stays non-writable for this user, no relay
answers and no installed rule covers it);
``install_usb_rule()`` installs ``/etc/udev/rules.d/60-pspurp-link.rules`` through ``pkexec`` (the desktop's own
password prompt) and re-triggers the rules.
"""
from __future__ import annotations

import atexit
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Optional

from . import paths

LINUX = sys.platform.startswith("linux")
BASE_PORT = 10000
TUNNEL_PORT = 10008
RULE_PATH = Path("/etc/udev/rules.d/60-pspurp-link.rules")
RULE_TEXT = ('# PSPURP: lets the logged-in user talk to a PSP running pspurp-link / PSPLink over USB (054c:01c9)\n'
             'SUBSYSTEM=="usb", ATTR{idVendor}=="054c", ATTR{idProduct}=="01c9", MODE="0666", TAG+="uaccess"\n')
RULE_EXPLAIN = ("PSPURP needs permission to talk to the PSP over USB. This installs one small system file, "
                f"{RULE_PATH}, that lets your user account open the PSP's link device (Sony 054c:01c9) "
                "and nothing else. Your system asks for your password once.")

_proc: Optional[subprocess.Popen] = None
_root: Optional[Path] = None


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def relay_binary() -> Optional[str]:
    return paths.bundled_tool("usbhostfs_pc") if LINUX else None


def host0_dir() -> Path:
    d = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pspurp" / "host0"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ours_running() -> bool:
    return _proc is not None and _proc.poll() is None


def ensure_relay(exe: Optional[str] = None) -> Optional[Path]:
    """Start the bundled relay (or ``exe``, e.g. a usbhostfs_pc from PATH) if no relay runs. Returns host0: of the
    relay we started (None: not ours / none). Every relay this process starts is tracked here, so ``stop_relay``
    (app exit, SIGTERM / SIGINT / SIGHUP via ``install_signal_handlers``) ends it."""
    global _proc, _root
    if not LINUX:
        return None
    if ours_running():
        return _root
    if port_open(BASE_PORT):
        return None   # someone else's relay (devhost.sh, run-ags.sh, another PSPURP): share it
    exe = exe or relay_binary()
    if exe is None:
        return None
    root = host0_dir()
    log = paths.app_cache_dir() / "usbhostfs_pc.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        out = open(log, "ab")
        _proc = subprocess.Popen([exe, "-c", str(root)], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                 start_new_session=True)
        out.close()
    except OSError:
        _proc = None
        return None
    _root = root
    atexit.register(stop_relay)
    return root


def stop_relay() -> None:
    """End the relay this process started (never anyone else's)."""
    global _proc
    p, _proc = _proc, None
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def install_signal_handlers(on_signal=None) -> None:
    """Main thread only (the app's start). SIGTERM / SIGINT / SIGHUP: the relay this process started is stopped
    (atexit does not run on a signal, and the relay is in its own session, so it would outlive the app), then
    ``on_signal(sig)`` (the app: a clean quit) or, without one, the default action. Someone else's relay is never
    touched: ``stop_relay`` only ends ours."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return

    def handler(sig, frame):  # noqa: ARG001
        stop_relay()
        if on_signal is not None:
            on_signal(sig)
        else:
            signal.signal(sig, signal.SIG_DFL)
            os.kill(os.getpid(), sig)

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        s = getattr(signal, name, None)
        if s is not None:
            try:
                signal.signal(s, handler)
            except (OSError, ValueError):
                pass


def status() -> dict:
    """For --selftest and the UI: binary, whether a relay / the tunnel answers, whether it is ours."""
    exe = relay_binary()
    return {"binary": exe, "runs": bool(exe) and _runs(exe), "relay_up": port_open(BASE_PORT),
            "tunnel_up": port_open(TUNNEL_PORT), "ours": ours_running()}


def _runs(exe: str) -> bool:
    try:
        return subprocess.run([exe, "-h"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---- USB permission ----------------------------------------------------------------------------------------

def link_device_nodes(devices: Path = Path("/sys/bus/usb/devices"), dev: Path = Path("/dev/bus/usb")) -> list:
    """/dev/bus/usb/BBB/DDD of every PSP on the bus as the link (054c:01c9)."""
    out = []
    try:
        entries = list(devices.iterdir())
    except OSError:
        return out
    for d in entries:
        try:
            if (d / "idVendor").read_text().strip().lower() != "054c" or \
                    (d / "idProduct").read_text().strip().lower() != "01c9":
                continue
            bus = int((d / "busnum").read_text())
            num = int((d / "devnum").read_text())
        except (OSError, ValueError):
            continue
        out.append(dev / f"{bus:03d}" / f"{num:03d}")
    return out


RULE_DIRS = (Path("/etc/udev/rules.d"), Path("/run/udev/rules.d"), Path("/usr/lib/udev/rules.d"),
             Path("/lib/udev/rules.d"))
SETTLE_S = 5.0   # a node this fresh may still be waiting for udev's MODE / uaccess ACL (re-enumeration)

ACCESS_NONE, ACCESS_OK, ACCESS_SETTLING, ACCESS_DENIED = "none", "ok", "settling", "denied"


def node_access(node: Path, now: Optional[float] = None, settle: float = SETTLE_S) -> str:
    """One device node: "ok" (this user may read+write it: owner / group / other bits or a uaccess ACL, which
    ``access(2)`` honours), "settling" (missing or changed in the last few seconds: udev may not have applied the
    rule yet) or "denied". Never opens the node: an open would fail with EBUSY while a relay holds the PSP."""
    import time
    try:
        st = node.stat()
    except OSError:
        return ACCESS_SETTLING
    if os.access(node, os.R_OK | os.W_OK) or (st.st_mode & 0o006) == 0o006:
        return ACCESS_OK
    if (now if now is not None else time.time()) - max(st.st_ctime, st.st_mtime) < settle:
        return ACCESS_SETTLING
    return ACCESS_DENIED


def usb_access(devices: Path = Path("/sys/bus/usb/devices"), dev: Path = Path("/dev/bus/usb"),
               now: Optional[float] = None) -> str:
    """The PSP's link nodes as a whole: "none" (no link on the bus), "ok" (any node usable), "settling", "denied"."""
    nodes = link_device_nodes(devices, dev)
    if not nodes:
        return ACCESS_NONE
    states = [node_access(n, now) for n in nodes]
    for s in (ACCESS_OK, ACCESS_SETTLING):
        if s in states:
            return s
    return ACCESS_DENIED


def rule_installed(dirs=RULE_DIRS) -> bool:
    """Some udev rule (ours, an older psplink one, a distro's) already grants the PSP's link (054c:01c9)."""
    for d in dirs:
        try:
            files = sorted(d.glob("*.rules"))
        except OSError:
            continue
        for f in files:
            try:
                text = f.read_text(errors="replace").lower()
            except OSError:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line.startswith("#") and "054c" in line and "01c9" in line and \
                        ("mode" in line or "uaccess" in line or "group" in line):
                    return True
    return False


def usb_setup_needed(devices: Path = Path("/sys/bus/usb/devices"), dev: Path = Path("/dev/bus/usb"),
                     relay_up: Optional[bool] = None, rule_dirs=RULE_DIRS, now: Optional[float] = None) -> bool:
    """The PSP's link is on the bus and this user really can't open it: the node stays non-writable past udev's
    settle time, no relay of another tool answers on port 10000 (devhost.sh & co. run with access that works;
    our own bundled relay listens on 10000 even without USB access, so it alone proves nothing; the UI also
    never asks while any relay is connected to the PSP), and no installed rule covers 054c:01c9 already (then a
    re-plug, not another rule, is the fix)."""
    if not LINUX:
        return False
    if usb_access(devices, dev, now) != ACCESS_DENIED:
        return False
    if relay_up if relay_up is not None else (port_open(BASE_PORT) and not ours_running()):
        return False
    return not rule_installed(rule_dirs)


def install_usb_rule() -> tuple:
    """(ok, message). Runs pkexec (graphical password prompt) to install the rule and re-trigger udev."""
    if not LINUX:
        return False, "Only needed on Linux."
    import shutil
    import tempfile
    pk = shutil.which("pkexec")
    if pk is None:
        return False, (f"pkexec is missing. Install the rule by hand: put this line into {RULE_PATH}\n\n"
                       f"{RULE_TEXT.splitlines()[1]}\n\nthen run: sudo udevadm control --reload-rules && "
                       "sudo udevadm trigger")
    with tempfile.NamedTemporaryFile("w", suffix=".rules", delete=False) as f:
        f.write(RULE_TEXT)
        tmp = f.name
    os.chmod(tmp, 0o644)
    script = (f'install -m 644 "{tmp}" "{RULE_PATH}" && udevadm control --reload-rules && '
              'udevadm trigger --subsystem-match=usb --attr-match=idVendor=054c')
    try:
        r = subprocess.run([pk, "/bin/sh", "-c", script], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Couldn't run pkexec: {e}"
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if r.returncode == 0:
        return True, "USB access is set up. If the PSP isn't found within a few seconds, unplug it and plug it in again."
    if r.returncode in (126, 127):
        return False, "The password prompt was cancelled; nothing was changed."
    return False, f"Setting up USB access failed: {(r.stderr or r.stdout).strip()[:300]}"
