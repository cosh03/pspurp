"""The PSP over its USB cable in developer mode (PSPLink): is it there, what is it doing (host0:/pspurp-status,
battery), and "open storage" on request.

The PSPURP launcher in developer mode keeps PSPLink's USB link up (054c:01c9). The PC side of that link is
``usbhostfs_pc`` (psplink-host/devhost.sh starts one; host0: = its first folder argument). The launcher reads
``host0:/pspurp-input`` (one command line, see pspurp-launcher src/pspurp_remote.c) and writes
``host0:/pspurp-status`` ("game=<id> remote=.. owner=.. writer=.. battery=<n> charging=<0|1>").

``<seq> storage open`` makes the launcher switch the link to USB mass storage (054c:01c8): the PC mounts the
memory stick, syncs, and ejects it with the normal safe eject; the PSP then goes back to its home screen and
PSPLink's link comes back. Other tools share host0: (press.sh, launch.sh, pspcmd.sh): this module only ever
writes its one command file and attaches to a running usbhostfs_pc instead of starting a second one.

Linux only (sysfs, /proc); elsewhere everything reports "none" and the PSP button works as before."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

SONY = "054c"
LINK_PIDS = {"01c9"}               # PSPLink's usbhostfs
STORAGE_PIDS = {"01c8", "02d2"}    # USB storage: the launcher's Connect to PC / the XMB's USB Connection

USB_NONE, USB_LINK, USB_STORAGE = "none", "link", "storage"


# ---- probes -----------------------------------------------------------------------------------------------

def usb_mode(devices: Path = Path("/sys/bus/usb/devices")) -> str:
    """What the PSP is on the bus as: "link" (PSPLink), "storage" or "none"."""
    found = USB_NONE
    try:
        entries = list(devices.iterdir())
    except OSError:
        return USB_NONE
    for d in entries:
        try:
            if (d / "idVendor").read_text().strip().lower() != SONY:
                continue
            pid = (d / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if pid in LINK_PIDS:
            return USB_LINK
        if pid in STORAGE_PIDS:
            found = USB_STORAGE
    return found


def is_psp_block(device: str, sys_block: Path = Path("/sys/class/block")) -> bool:
    """/dev/sda1 (or sda) is a PSP's memory stick on USB (a Sony USB device above it in sysfs)."""
    name = Path(device).name
    try:
        p = (sys_block / name).resolve()
    except OSError:
        return False
    for _ in range(12):
        if p == p.parent:
            break
        try:
            if (p / "idVendor").read_text().strip().lower() == SONY:
                return True
        except OSError:
            pass
        p = p.parent
    return False


def host0_from_cmdline(argv: list[str], cwd: str) -> Path:
    """usbhostfs_pc's host0: = its first non-option argument (options -b -p -f -t -s take a value)."""
    skip = False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a in ("-b", "-p", "-f", "-t", "-s"):
            skip = True
            continue
        if a.startswith("-"):
            continue
        p = Path(a)
        return p if p.is_absolute() else Path(cwd) / p
    return Path(cwd)


def find_host0(proc: Path = Path("/proc")) -> Optional[Path]:
    """host0: folder of the running usbhostfs_pc (any tool's), or None."""
    try:
        pids = [p for p in proc.iterdir() if p.name.isdigit()]
    except OSError:
        return None
    for p in pids:
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
            if not argv or Path(argv[0].decode(errors="replace")).name != "usbhostfs_pc":
                continue
            argv = [a.decode(errors="replace") for a in argv if a]
            cwd = os.readlink(p / "cwd")
        except OSError:
            continue
        root = host0_from_cmdline(argv, cwd)
        if root.is_dir():
            return root
    return None


def psplink_host_dir() -> Optional[Path]:
    """The psplink-host tools folder (developer setup), if this machine has one."""
    env = os.environ.get("PSPURP_PSPLINK_HOST")
    for c in ([Path(env)] if env else []) + [Path.home() / "psp-easyrpg" / "psplink-host"]:
        if (c / "usbhostfs_pc").is_file():
            return c
    return None


def start_host() -> Optional[Path]:
    """No usbhostfs_pc running while the link is on the bus: start one the way the tools do (devhost.sh, which
    other tools then share), else the bundled relay (core/link_relay.py, stopped at exit), else a usbhostfs_pc
    from PATH serving a cache folder. Returns host0:. Never starts anything on Windows / macOS."""
    tools = psplink_host_dir()
    try:
        if tools is not None and (tools / "devhost.sh").is_file():
            r = subprocess.run([str(tools / "devhost.sh")], capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                if line.startswith("HOST0="):
                    return Path(line[6:])
            return None
        from . import link_relay
        root = link_relay.ensure_relay()   # the bundled relay (Linux AppImage); None if another one runs
        if root is not None or link_relay.port_open(link_relay.BASE_PORT):
            return root or find_host0()
        if not link_relay.LINUX:
            return None
        exe = shutil.which("usbhostfs_pc")
        if exe is None:
            return None
        root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "pspurp" / "host0"
        root.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([exe, "-c", str(root)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return root
    except (OSError, subprocess.SubprocessError):
        return None


def parse_status(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for w in (text or "").split():
        k, eq, v = w.partition("=")
        if eq:
            out[k] = v
    return out


def read_status(root: Optional[Path]) -> Optional[dict[str, str]]:
    if root is None:
        return None
    try:
        return parse_status((root / "pspurp-status").read_text(errors="replace"))
    except OSError:
        return None


def send_storage_open(root: Path) -> str:
    """Writes the command (atomically, like the tools); returns the line so it can be taken back later."""
    seq = int(time.time() * 10) % 1_000_000_000
    line = f"{seq} storage open\n"
    tmp = root / ".pspurp-input.app"
    tmp.write_text(line)
    os.replace(tmp, root / "pspurp-input")
    return line


def clear_command(root: Optional[Path], line: str) -> None:
    """Remove our command once it was acted on (a launcher started later must not replay it), unless another
    tool's command replaced it already."""
    if root is None or not line:
        return
    f = root / "pspurp-input"
    try:
        if f.read_text() == line:
            f.unlink()
    except OSError:
        pass


# ---- state machine ----------------------------------------------------------------------------------------

NOT_CONNECTED, CONNECTED, OPENING, STORAGE, EJECTING = "not_connected", "connected", "opening", "storage", "ejecting"

OPEN_TIMEOUT = 25.0      # command sent -> storage on the bus and mounted
EJECT_TIMEOUT = 45.0     # eject finished (unmounted, powered off) -> PSPLink back


@dataclass
class Snapshot:
    usb: str = USB_NONE                       # usb_mode()
    status: Optional[dict] = None             # host0:/pspurp-status (developer mode)
    card_mounted: bool = False                # the app has a memory stick open


@dataclass
class LinkMachine:
    """The PSP button's states. Pure: feed it snapshots (update) and the user's actions; it returns what to do
    ("send_open", "clear_cmd", "mount") and keeps a label."""
    clock: Callable[[], float] = time.monotonic
    state: str = NOT_CONNECTED
    message: str = ""                         # the last problem, for a tooltip / dialog
    status: dict = field(default_factory=dict)
    _t0: float = 0.0
    _mount_at: float = 0.0          # last "mount" asked (again every 3 s: the drive can show up late)
    _eject_running: bool = False

    # -- user actions --
    def can_open(self) -> tuple[bool, str]:
        if self.state != CONNECTED:
            return False, ""
        game = self.status.get("game", "")
        if game and game != "launcher":
            return False, "The PSP is in a game. Go back to the PSPURP home screen on the PSP, then try again."
        return True, ""

    def request_open(self) -> list[str]:
        ok, why = self.can_open()
        if not ok:
            if why:
                self.message = why
            return []
        self.state, self._t0, self._mount_at, self.message = OPENING, self.clock(), 0.0, ""
        return ["send_open"]

    def eject_started(self) -> None:
        self.state, self._t0, self._eject_running = EJECTING, self.clock(), True

    def eject_finished(self) -> None:
        """The PC side is done (flush + unmount can take a while): the PSP's way back is timed from here."""
        self._t0, self._eject_running = self.clock(), False

    def eject_failed(self) -> None:
        self._eject_running = False
        if self.state == EJECTING:
            self.state = STORAGE

    # -- polling --
    def update(self, snap: Snapshot) -> list[str]:
        now = self.clock()
        if snap.status is not None and snap.usb == USB_LINK:
            self.status = dict(snap.status)
        acts: list[str] = []
        if self.state == OPENING:
            if snap.usb == USB_STORAGE:
                if snap.card_mounted:
                    self.state = STORAGE
                    acts.append("clear_cmd")
                elif not self._mount_at or now - self._mount_at >= 3.0:
                    self._mount_at = now
                    acts.append("mount")
                if self.state == OPENING and now - self._t0 > OPEN_TIMEOUT + 20:
                    self.state = STORAGE   # on the bus but not opened: the page offers "Open memory stick"
                return acts
            if now - self._t0 > OPEN_TIMEOUT:
                self.message = ("The PSP didn't switch to USB storage. Make sure the PSPURP home screen is showing "
                                "(not a game or a menu) and try again.")
                acts.append("clear_cmd")
                self.state = self._derive(snap)
            return acts
        if self.state == EJECTING:
            if snap.usb == USB_LINK:
                self.state = CONNECTED
            elif snap.usb != USB_LINK and not self._eject_running and now - self._t0 > EJECT_TIMEOUT:
                self.state = self._derive(snap)   # the PSP didn't come back on its link
            return acts
        self.state = self._derive(snap)
        return acts

    @staticmethod
    def _derive(snap: Snapshot) -> str:
        if snap.usb == USB_STORAGE or snap.card_mounted:
            return STORAGE
        if snap.usb == USB_LINK:
            return CONNECTED
        return NOT_CONNECTED

    # -- presentation --
    def label(self) -> str:
        if self.state == CONNECTED:
            b = self.status.get("battery", "")
            return f"Connected · {b}%" if b.isdigit() else "Connected"
        return {NOT_CONNECTED: "Not connected", OPENING: "Opening…", STORAGE: "Storage open",
                EJECTING: "Ejecting…"}[self.state]

    def icon(self) -> str:
        return "psp"   # the PSP in every state; the label says whether its storage is open
